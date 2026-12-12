"""Track D shared relation/authority/cache primitives and Track E derived lineage store."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    """Serialize a value deterministically for hashing and storage."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class AuthorityViolationError(PermissionError):
    """Raised when an operation or promotion violates an AuthorityContract."""


class RelationKind(str, Enum):
    """Typed relation kinds between skills, policies, and modules."""

    REQUIRES = "REQUIRES"
    CONFLICTS_WITH = "CONFLICTS_WITH"
    DUPLICATES = "DUPLICATES"
    SPECIALIZES = "SPECIALIZES"
    EXTENDS = "EXTENDS"
    ALTERNATIVE_TO = "ALTERNATIVE_TO"
    SUPERSEDES = "SUPERSEDES"
    VERIFIES = "VERIFIES"
    IMPLEMENTS_CAPABILITY = "IMPLEMENTS_CAPABILITY"


class DerivationMethod(str, Enum):
    """Provenance method by which a relation candidate was derived."""

    EXPLICIT = "EXPLICIT"
    DETERMINISTIC = "DETERMINISTIC"
    INFERRED_LLM = "INFERRED_LLM"
    HUMAN_VERIFIED = "HUMAN_VERIFIED"


class VerificationStatus(str, Enum):
    """Verification lifecycle status of a relation candidate."""

    CANDIDATE = "CANDIDATE"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"
    STALE = "STALE"


class ApplicationAuthority(str, Enum):
    """Authority level governing how a candidate or decision may be applied."""

    ADVISORY = "ADVISORY"
    OPERATIONAL_DELEGATED = "OPERATIONAL_DELEGATED"
    HARD_NORMATIVE = "HARD_NORMATIVE"


_AUTHORITY_RANK: dict[ApplicationAuthority, int] = {
    ApplicationAuthority.ADVISORY: 1,
    ApplicationAuthority.OPERATIONAL_DELEGATED: 2,
    ApplicationAuthority.HARD_NORMATIVE: 3,
}


@dataclass(frozen=True)
class SourceSpan:
    """Exact immutable source location for an artifact span."""

    artifact_id: str
    version: str
    content_hash: str
    rel_path: str
    start_line: int
    end_line: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "version": self.version,
            "content_hash": self.content_hash,
            "rel_path": self.rel_path,
            "start_line": self.start_line,
            "end_line": self.end_line,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SourceSpan:
        return cls(
            artifact_id=str(data["artifact_id"]),
            version=str(data["version"]),
            content_hash=str(data["content_hash"]),
            rel_path=str(data["rel_path"]),
            start_line=int(data["start_line"]),
            end_line=int(data["end_line"]),
        )


@dataclass(frozen=True)
class RelationCandidate:
    """Potential or verified relation between two artifact spans."""

    candidate_id: str
    kind: RelationKind
    source_span: SourceSpan
    target_span: SourceSpan
    condition_expr: str | None = None
    derivation_method: DerivationMethod = DerivationMethod.EXPLICIT
    verification_status: VerificationStatus = VerificationStatus.CANDIDATE
    application_authority: ApplicationAuthority = ApplicationAuthority.ADVISORY
    rationale: str = ""
    provenance: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now_iso)


@dataclass(frozen=True)
class AuthorityContract:
    """Bounded authority contract constraining actors and normative expansion."""

    actor_id: str
    max_authority: ApplicationAuthority
    can_expand_normative: bool = False
    allowed_operations: tuple[str, ...] = ()

    def validate_candidate_application(
        self,
        candidate: RelationCandidate,
        target_authority: ApplicationAuthority | None = None,
        operation: str | None = None,
    ) -> ApplicationAuthority:
        """Validate whether this contract may apply or promote the candidate.

        Hard invariants:
        - `INFERRED_LLM` candidates with `VerificationStatus.CANDIDATE` (or any
          unverified status) can NEVER be promoted to `HARD_NORMATIVE`.
        - Normative expansion (`HARD_NORMATIVE` promotion/creation) is blocked
          unless `can_expand_normative` is True and the candidate is verified.
        - `OPERATIONAL_DELEGATED` decisions require `operation` to be within
          `allowed_operations` when an operation is specified.
        """
        effective = target_authority or candidate.application_authority

        if _AUTHORITY_RANK[effective] > _AUTHORITY_RANK[self.max_authority]:
            raise AuthorityViolationError(
                f"Actor {self.actor_id!r} max_authority={self.max_authority.value} "
                f"cannot apply {effective.value}"
            )

        if effective == ApplicationAuthority.HARD_NORMATIVE:
            if (
                candidate.derivation_method == DerivationMethod.INFERRED_LLM
                and candidate.verification_status == VerificationStatus.CANDIDATE
            ):
                raise AuthorityViolationError(
                    f"INFERRED_LLM candidate {candidate.candidate_id!r} with status "
                    f"CANDIDATE cannot be promoted to HARD_NORMATIVE without verification"
                )
            if candidate.verification_status in (
                VerificationStatus.CANDIDATE,
                VerificationStatus.REJECTED,
                VerificationStatus.STALE,
            ):
                raise AuthorityViolationError(
                    f"Candidate {candidate.candidate_id!r} with status "
                    f"{candidate.verification_status.value} cannot be applied as HARD_NORMATIVE"
                )
            if (
                candidate.application_authority != ApplicationAuthority.HARD_NORMATIVE
                and not self.can_expand_normative
            ):
                raise AuthorityViolationError(
                    f"Actor {self.actor_id!r} cannot expand normative authority "
                    f"(can_expand_normative=False)"
                )

        if effective == ApplicationAuthority.OPERATIONAL_DELEGATED:
            if candidate.verification_status in (
                VerificationStatus.REJECTED,
                VerificationStatus.STALE,
            ):
                raise AuthorityViolationError(
                    f"Candidate {candidate.candidate_id!r} with status "
                    f"{candidate.verification_status.value} cannot be applied"
                )
            if operation is not None and operation not in self.allowed_operations:
                raise AuthorityViolationError(
                    f"Operation {operation!r} is not in allowed_operations for {self.actor_id!r}"
                )

        if operation is not None and effective == ApplicationAuthority.HARD_NORMATIVE:
            if not self.can_expand_normative and operation not in self.allowed_operations:
                raise AuthorityViolationError(
                    f"Normative operation {operation!r} denied for {self.actor_id!r}"
                )

        return effective

    def authorize_normative_expansion(self, candidate: RelationCandidate) -> None:
        """Explicitly check whether normative expansion is allowed for a candidate."""
        if not self.can_expand_normative:
            raise AuthorityViolationError(
                f"Actor {self.actor_id!r} is not permitted to expand normative rules"
            )
        self.validate_candidate_application(
            candidate, target_authority=ApplicationAuthority.HARD_NORMATIVE
        )


@dataclass(frozen=True)
class ResolutionDecision:
    """Cached or freshly computed policy/relation resolution decision."""

    decision_id: str
    cache_key: str
    outcome: str
    selected_ids: tuple[str, ...] | list[str]
    blocked_reasons: tuple[str, ...] | list[str]
    applied_candidates: tuple[str, ...] | list[str]
    authority_used: ApplicationAuthority
    resolved_at: str = field(default_factory=_utc_now_iso)


def _normalize_artifact_hashes(
    artifact_hashes: Mapping[str, str] | Sequence[tuple[str, str]] | Sequence[str],
) -> list[Any]:
    if isinstance(artifact_hashes, Mapping):
        return sorted((str(k), str(v)) for k, v in artifact_hashes.items())
    items: list[Any] = []
    for entry in artifact_hashes:
        if isinstance(entry, (tuple, list)) and len(entry) == 2:
            items.append([str(entry[0]), str(entry[1])])
        else:
            items.append(str(entry))
    return sorted(items)


def compute_cache_key(
    artifact_hashes: Mapping[str, str] | Sequence[tuple[str, str]] | Sequence[str],
    overlay_order: Sequence[str],
    scope_identity: Mapping[str, Any] | Sequence[Any] | str,
    vocab_version: str,
    authority_id: str,
    resolver_version: str,
    rule_set_hash: str,
    facts_hash: str,
    session_generation: int | str,
) -> str:
    """Compute a deterministic SHA-256 cache key over all 9 sensitivity components."""
    payload = {
        "1_artifact_hashes": _normalize_artifact_hashes(artifact_hashes),
        "2_overlay_order": [str(item) for item in overlay_order],
        "3_scope_identity": scope_identity,
        "4_vocab_version": str(vocab_version),
        "5_authority_id": str(authority_id),
        "6_resolver_version": str(resolver_version),
        "7_rule_set_hash": str(rule_set_hash),
        "8_facts_hash": str(facts_hash),
        "9_session_generation": str(session_generation),
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


class _SqliteWalBase:
    """Minimal SQLite WAL connection manager for Track D/E stores."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        raise NotImplementedError


class RelationCacheStore(_SqliteWalBase):
    """SQLite WAL store for relation candidates, cached decisions, and reverse-dependency invalidation."""

    compute_cache_key = staticmethod(compute_cache_key)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS relation_candidates (
                    candidate_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    source_span_json TEXT NOT NULL,
                    target_span_json TEXT NOT NULL,
                    condition_expr TEXT,
                    derivation_method TEXT NOT NULL,
                    verification_status TEXT NOT NULL,
                    application_authority TEXT NOT NULL,
                    rationale TEXT NOT NULL DEFAULT '',
                    provenance_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS resolution_decisions (
                    cache_key TEXT PRIMARY KEY,
                    decision_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    selected_ids_json TEXT NOT NULL,
                    blocked_reasons_json TEXT NOT NULL,
                    applied_candidates_json TEXT NOT NULL,
                    authority_used TEXT NOT NULL,
                    resolved_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'VALID'
                );

                CREATE TABLE IF NOT EXISTS reverse_dependency_index (
                    artifact_key TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    PRIMARY KEY (artifact_key, cache_key),
                    FOREIGN KEY (cache_key)
                        REFERENCES resolution_decisions(cache_key)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_reverse_dep_artifact
                    ON reverse_dependency_index(artifact_key);
                """
            )

    def put_candidate(self, candidate: RelationCandidate) -> None:
        """Insert or update a RelationCandidate."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO relation_candidates (
                    candidate_id, kind, source_span_json, target_span_json,
                    condition_expr, derivation_method, verification_status,
                    application_authority, rationale, provenance_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(candidate_id) DO UPDATE SET
                    kind = excluded.kind,
                    source_span_json = excluded.source_span_json,
                    target_span_json = excluded.target_span_json,
                    condition_expr = excluded.condition_expr,
                    derivation_method = excluded.derivation_method,
                    verification_status = excluded.verification_status,
                    application_authority = excluded.application_authority,
                    rationale = excluded.rationale,
                    provenance_json = excluded.provenance_json,
                    created_at = excluded.created_at
                """,
                (
                    candidate.candidate_id,
                    candidate.kind.value,
                    _canonical_json(candidate.source_span.to_dict()),
                    _canonical_json(candidate.target_span.to_dict()),
                    candidate.condition_expr,
                    candidate.derivation_method.value,
                    candidate.verification_status.value,
                    candidate.application_authority.value,
                    candidate.rationale,
                    _canonical_json(candidate.provenance),
                    candidate.created_at,
                ),
            )

    def get_candidate(self, candidate_id: str) -> RelationCandidate | None:
        """Retrieve a RelationCandidate by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM relation_candidates WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
        if row is None:
            return None
        return RelationCandidate(
            candidate_id=row["candidate_id"],
            kind=RelationKind(row["kind"]),
            source_span=SourceSpan.from_dict(json.loads(row["source_span_json"])),
            target_span=SourceSpan.from_dict(json.loads(row["target_span_json"])),
            condition_expr=row["condition_expr"],
            derivation_method=DerivationMethod(row["derivation_method"]),
            verification_status=VerificationStatus(row["verification_status"]),
            application_authority=ApplicationAuthority(row["application_authority"]),
            rationale=row["rationale"],
            provenance=json.loads(row["provenance_json"]),
            created_at=row["created_at"],
        )

    def put_decision(
        self,
        decision: ResolutionDecision,
        dependency_keys: Sequence[str],
    ) -> None:
        """Persist a ResolutionDecision and register its reverse-dependency keys."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO resolution_decisions (
                    cache_key, decision_id, outcome, selected_ids_json,
                    blocked_reasons_json, applied_candidates_json,
                    authority_used, resolved_at, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'VALID')
                ON CONFLICT(cache_key) DO UPDATE SET
                    decision_id = excluded.decision_id,
                    outcome = excluded.outcome,
                    selected_ids_json = excluded.selected_ids_json,
                    blocked_reasons_json = excluded.blocked_reasons_json,
                    applied_candidates_json = excluded.applied_candidates_json,
                    authority_used = excluded.authority_used,
                    resolved_at = excluded.resolved_at,
                    status = 'VALID'
                """,
                (
                    decision.cache_key,
                    decision.decision_id,
                    decision.outcome,
                    _canonical_json(list(decision.selected_ids)),
                    _canonical_json(list(decision.blocked_reasons)),
                    _canonical_json(list(decision.applied_candidates)),
                    decision.authority_used.value,
                    decision.resolved_at,
                ),
            )
            conn.execute(
                "DELETE FROM reverse_dependency_index WHERE cache_key = ?",
                (decision.cache_key,),
            )
            unique_deps = sorted({str(k) for k in dependency_keys if str(k)})
            conn.executemany(
                "INSERT INTO reverse_dependency_index (artifact_key, cache_key) VALUES (?, ?)",
                [(dep, decision.cache_key) for dep in unique_deps],
            )

    def get_decision(self, cache_key: str) -> ResolutionDecision | None:
        """Fetch a valid cached decision. Fail-closed: miss or STALE returns None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM resolution_decisions WHERE cache_key = ? AND status = 'VALID'",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        return ResolutionDecision(
            decision_id=row["decision_id"],
            cache_key=row["cache_key"],
            outcome=row["outcome"],
            selected_ids=list(json.loads(row["selected_ids_json"])),
            blocked_reasons=list(json.loads(row["blocked_reasons_json"])),
            applied_candidates=list(json.loads(row["applied_candidates_json"])),
            authority_used=ApplicationAuthority(row["authority_used"]),
            resolved_at=row["resolved_at"],
        )

    def invalidate_artifact(self, artifact_key: str) -> int:
        """Mark all cached decisions depending on `artifact_key` as STALE and return count."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE resolution_decisions
                SET status = 'STALE'
                WHERE status != 'STALE'
                  AND cache_key IN (
                      SELECT cache_key
                      FROM reverse_dependency_index
                      WHERE artifact_key = ?
                  )
                """,
                (artifact_key,),
            )
            return int(cursor.rowcount)


class TransformationOp(str, Enum):
    """Structural transformation operations in the many-to-many lineage DAG."""

    ATOMIZE = "ATOMIZE"
    CONSOLIDATE = "CONSOLIDATE"
    MODULARIZE = "MODULARIZE"
    REPAIR = "REPAIR"
    COMPRESS = "COMPRESS"
    EXTRACT = "EXTRACT"


_VALID_DERIVED_STATUSES = frozenset({"active", "staged_conflict", "superseded"})


@dataclass(frozen=True)
class DerivedArtifactRecord:
    """Lineage record for a derived skill/module artifact."""

    derived_id: str
    version: str
    op: TransformationOp
    source_hashes: dict[str, str]
    patch_intents: list[dict[str, Any]]
    active_revision: str
    status: str = "active"


@dataclass(frozen=True)
class ReconcileOutcome:
    """Outcome of reconciling an upstream source update against a derived artifact."""

    derived_id: str
    op: TransformationOp
    source_skill_id: str
    old_hash: str
    new_hash: str
    status: str
    active_revision: str
    staged_revision: str
    affected_sources: dict[str, str]
    conflict_reason: str


class DerivedLineageStore(_SqliteWalBase):
    """SQLite WAL store for many-to-many derived structural transformations (Track E)."""

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS derived_artifacts (
                    derived_id TEXT PRIMARY KEY,
                    version TEXT NOT NULL,
                    op TEXT NOT NULL,
                    source_hashes_json TEXT NOT NULL,
                    patch_intents_json TEXT NOT NULL,
                    active_revision TEXT NOT NULL,
                    staged_revision TEXT,
                    status TEXT NOT NULL,
                    conflict_reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS derived_source_edges (
                    derived_id TEXT NOT NULL,
                    source_skill_id TEXT NOT NULL,
                    source_hash TEXT NOT NULL,
                    PRIMARY KEY (derived_id, source_skill_id),
                    FOREIGN KEY (derived_id)
                        REFERENCES derived_artifacts(derived_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_derived_source_skill
                    ON derived_source_edges(source_skill_id);
                """
            )

    def record_transformation(
        self,
        derived_id: str,
        version: str,
        op: TransformationOp,
        source_hashes: Mapping[str, str],
        patch_intents: Sequence[Mapping[str, Any]],
        active_revision: str,
        status: str = "active",
    ) -> DerivedArtifactRecord:
        """Record a 1-to-N, N-to-1, or 1-to-1 derived structural transformation."""
        if status not in _VALID_DERIVED_STATUSES:
            raise ValueError(f"Invalid derived artifact status: {status!r}")
        normalized_sources = {str(k): str(v) for k, v in source_hashes.items()}
        normalized_intents = [dict(item) for item in patch_intents]
        now = _utc_now_iso()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO derived_artifacts (
                    derived_id, version, op, source_hashes_json,
                    patch_intents_json, active_revision, staged_revision,
                    status, conflict_reason, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, '', ?)
                ON CONFLICT(derived_id) DO UPDATE SET
                    version = excluded.version,
                    op = excluded.op,
                    source_hashes_json = excluded.source_hashes_json,
                    patch_intents_json = excluded.patch_intents_json,
                    active_revision = excluded.active_revision,
                    staged_revision = NULL,
                    status = excluded.status,
                    conflict_reason = '',
                    updated_at = excluded.updated_at
                """,
                (
                    derived_id,
                    version,
                    op.value,
                    _canonical_json(normalized_sources),
                    _canonical_json(normalized_intents),
                    active_revision,
                    status,
                    now,
                ),
            )
            conn.execute(
                "DELETE FROM derived_source_edges WHERE derived_id = ?",
                (derived_id,),
            )
            conn.executemany(
                """
                INSERT INTO derived_source_edges (derived_id, source_skill_id, source_hash)
                VALUES (?, ?, ?)
                """,
                [(derived_id, src_id, src_hash) for src_id, src_hash in normalized_sources.items()],
            )

        return DerivedArtifactRecord(
            derived_id=derived_id,
            version=version,
            op=op,
            source_hashes=normalized_sources,
            patch_intents=normalized_intents,
            active_revision=active_revision,
            status=status,
        )

    def get_derived_artifact(self, derived_id: str) -> DerivedArtifactRecord | None:
        """Retrieve a DerivedArtifactRecord by derived_id."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM derived_artifacts WHERE derived_id = ?",
                (derived_id,),
            ).fetchone()
        if row is None:
            return None
        return DerivedArtifactRecord(
            derived_id=row["derived_id"],
            version=row["version"],
            op=TransformationOp(row["op"]),
            source_hashes=dict(json.loads(row["source_hashes_json"])),
            patch_intents=list(json.loads(row["patch_intents_json"])),
            active_revision=row["active_revision"],
            status=row["status"],
        )

    def reconcile_upstream_update(
        self,
        source_skill_id: str,
        old_hash: str,
        new_hash: str,
    ) -> list[ReconcileOutcome]:
        """Stage conflicts on all derived artifacts depending on `source_skill_id`.

        Preserves `active_revision` (last-known-good) untouched while marking
        affected derived artifacts as `staged_conflict`.
        """
        if old_hash == new_hash:
            return []

        now = _utc_now_iso()
        outcomes: list[ReconcileOutcome] = []

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT da.*
                FROM derived_artifacts da
                JOIN derived_source_edges dse ON da.derived_id = dse.derived_id
                WHERE dse.source_skill_id = ?
                  AND da.status != 'superseded'
                ORDER BY da.derived_id ASC
                """,
                (source_skill_id,),
            ).fetchall()

            for row in rows:
                source_hashes = dict(json.loads(row["source_hashes_json"]))
                recorded_hash = source_hashes.get(source_skill_id, "")
                if recorded_hash and recorded_hash != old_hash and recorded_hash == new_hash:
                    continue

                staged_revision = f"staged:{source_skill_id}:{new_hash[:12]}"
                conflict_reason = (
                    f"NEEDS_RESOLUTION: upstream {source_skill_id!r} changed "
                    f"{old_hash} -> {new_hash}"
                )
                conn.execute(
                    """
                    UPDATE derived_artifacts
                    SET status = 'staged_conflict',
                        staged_revision = ?,
                        conflict_reason = ?,
                        updated_at = ?
                    WHERE derived_id = ?
                    """,
                    (staged_revision, conflict_reason, now, row["derived_id"]),
                )
                outcomes.append(
                    ReconcileOutcome(
                        derived_id=row["derived_id"],
                        op=TransformationOp(row["op"]),
                        source_skill_id=source_skill_id,
                        old_hash=old_hash,
                        new_hash=new_hash,
                        status="staged_conflict",
                        active_revision=row["active_revision"],
                        staged_revision=staged_revision,
                        affected_sources=source_hashes,
                        conflict_reason=conflict_reason,
                    )
                )

        return outcomes
