"""Atomic per-session state persistence, compaction recovery, and privacy-safe JSONL tracing."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .models import Scope, TraceStage, utc_now_iso

_SAFE_SESSION_RE = re.compile(r"[^A-Za-z0-9_.-]+")

_DIRECTIVE_PATTERNS: tuple[tuple[re.Pattern[str], str, str, str, bool], ...] = (
    (
        re.compile(
            r"\b(?:do\s+not|don't|never|no\s+git)\s+push\b"
            r"|(?<![A-Za-zА-Яа-яЁё0-9_])(?:не\s+пушь(?:те)?|не\s+пушить|без\s+push)(?![A-Za-zА-Яа-яЁё0-9_])",
            re.IGNORECASE,
        ),
        "forbid_push",
        "git_push",
        "forbid",
        False,
    ),
    (
        re.compile(
            r"\b(?:do\s+not|don't|never)\s+commit\b"
            r"|(?<![A-Za-zА-Яа-яЁё0-9_])(?:не\s+коммить(?:те)?|без\s+коммитов)(?![A-Za-zА-Яа-яЁё0-9_])",
            re.IGNORECASE,
        ),
        "forbid_commit",
        "git_commit",
        "forbid",
        False,
    ),
    (
        re.compile(
            r"\bread[-\s]?only\b"
            r"|(?<![A-Za-zА-Яа-яЁё0-9_])(?:только\s+(?:для\s+)?чтения|только\s+чтение|режим\s+чтения)(?![A-Za-zА-Яа-яЁё0-9_])",
            re.IGNORECASE,
        ),
        "read_only",
        "write",
        "forbid",
        False,
    ),
    (
        re.compile(
            r"\b(?:do\s+not|don't|never)\s+(?:modify|edit|touch|change)\s+([^\n,;!?]+?)(?=\s*(?:[,;!?]|\.(?:\s|$)|\n|$))"
            r"|(?<![A-Za-zА-Яа-яЁё0-9_])(?:без\s+изменений\s+в|не\s+(?:изменяй|меняй|трогай)(?:те)?)\s+([^\n,;!?]+?)(?=\s*(?:[,;!?]|\.(?:\s|$)|\n|$))",
            re.IGNORECASE,
        ),
        "forbid_modify",
        "modify",
        "forbid",
        True,
    ),
)


def extract_session_directives(prompt: str) -> list[dict[str, Any]]:
    """Deterministically extract explicit user constraints from a prompt as candidate directives."""
    if not isinstance(prompt, str) or not prompt.strip():
        return []

    directives: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()

    for pattern, constraint_type, operation, modality, has_target in _DIRECTIVE_PATTERNS:
        for match in pattern.finditer(prompt):
            raw_text = match.group(0).strip()
            target: str | None = None
            if has_target:
                for grp in match.groups():
                    if grp and grp.strip():
                        target = grp.strip().strip("\"'`")
                        break

            canonical_key = f"{modality}|{constraint_type}|{operation}|{target or ''}".lower()
            directive_hash = hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()
            if directive_hash in seen_hashes:
                continue
            seen_hashes.add(directive_hash)

            entry: dict[str, Any] = {
                "directive_id": f"dir_{directive_hash[:12]}",
                "directive_hash": directive_hash,
                "source": "user_prompt",
                "scope": "session",
                "modality": modality,
                "constraint_type": constraint_type,
                "operation": operation,
                "text": raw_text,
                "inheritable": True,
            }
            if target is not None:
                entry["target"] = target
            directives.append(entry)

    return directives


class SessionIdentityError(ValueError):
    """Raised when a sessionful mutating operation lacks an explicit non-default session_id."""


def validate_session_id(session_id: str | None) -> str:
    """Validate that session_id is an explicit, non-empty, non-'default' identifier."""
    if not isinstance(session_id, str):
        raise SessionIdentityError("Explicit non-empty session_id is required")
    cleaned = session_id.strip()
    if not cleaned or cleaned == "default":
        raise SessionIdentityError(
            "Explicit non-default session_id is required (missing, empty, or 'default' is rejected)"
        )
    return cleaned

# Keys that must NEVER be written into trace.jsonl or native_sources_seen
_FORBIDDEN_BODY_KEYS = frozenset(
    {
        "body",
        "text",
        "raw_body",
        "content",
        "raw_content",
        "instructions",
        "extra_instructions",
        "native_body",
        "note",
    }
)


def _sanitize_session_id(session_id: str) -> str:
    cleaned = _SAFE_SESSION_RE.sub("_", session_id.strip())
    return cleaned or "default"


def _strip_private_bodies(data: dict[str, Any]) -> dict[str, Any]:
    """Recursively remove any body/text fields so private content never leaks into traces."""
    clean: dict[str, Any] = {}
    for k, v in data.items():
        if k.lower() in _FORBIDDEN_BODY_KEYS:
            continue
        if isinstance(v, dict):
            clean[k] = _strip_private_bodies(v)
        elif isinstance(v, list):
            clean[k] = [
                _strip_private_bodies(item) if isinstance(item, dict) else item
                for item in v
            ]
        else:
            clean[k] = v
    return clean


def _normalize_native_fingerprint(entry: dict[str, Any] | str) -> dict[str, Any]:
    """Extract only fingerprint metadata from a native source entry (never body text)."""
    if isinstance(entry, str):
        return {
            "source_id": entry,
            "sha256": hashlib.sha256(entry.encode("utf-8")).hexdigest(),
            "seen_at": utc_now_iso(),
        }
    source_id = str(entry.get("source_id") or entry.get("path") or entry.get("id") or "native")
    sha256 = str(entry.get("sha256") or entry.get("fingerprint") or entry.get("content_hash") or "")
    if not sha256:
        sha256 = hashlib.sha256(source_id.encode("utf-8")).hexdigest()
    return {
        "source_id": source_id,
        "sha256": sha256,
        "seen_at": str(entry.get("seen_at") or utc_now_iso()),
    }


@dataclass
class SessionState:
    """Persisted per-session AIR runtime state."""

    session_id: str
    generation: int = 0
    updated_at: str = field(default_factory=utc_now_iso)
    directives: list[dict[str, Any]] = field(default_factory=list)
    loaded_skills: list[dict[str, Any]] = field(default_factory=list)
    native_sources_seen: list[dict[str, Any]] = field(default_factory=list)
    compaction_count: int = 0
    parent_session_id: str | None = None
    project_id: str | None = None
    profile_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "generation": self.generation,
            "updated_at": self.updated_at,
            "directives": list(self.directives),
            "loaded_skills": list(self.loaded_skills),
            "native_sources_seen": list(self.native_sources_seen),
            "compaction_count": self.compaction_count,
            "parent_session_id": self.parent_session_id,
            "project_id": self.project_id,
            "profile_id": self.profile_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionState:
        raw_parent = data.get("parent_session_id")
        raw_project = data.get("project_id")
        raw_profile = data.get("profile_id")
        return cls(
            session_id=str(data.get("session_id") or "default"),
            generation=int(data.get("generation") or 0),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
            directives=list(data.get("directives") or []),
            loaded_skills=list(data.get("loaded_skills") or []),
            native_sources_seen=[
                _normalize_native_fingerprint(x)
                for x in (data.get("native_sources_seen") or [])
            ],
            compaction_count=int(data.get("compaction_count") or 0),
            parent_session_id=str(raw_parent) if raw_parent is not None else None,
            project_id=str(raw_project) if raw_project is not None else None,
            profile_id=str(raw_profile) if raw_profile is not None else None,
        )


@dataclass(frozen=True)
class RecoveryPlan:
    """Compact compaction/resume recovery plan without duplicating native bodies."""

    session_id: str
    generation: int
    compaction_count: int
    recovered_at: str
    skills_to_reexpose: list[dict[str, Any]] = field(default_factory=list)
    directives: list[dict[str, Any]] = field(default_factory=list)
    native_sources_seen: list[dict[str, Any]] = field(default_factory=list)
    verified_skills: list[dict[str, Any]] = field(default_factory=list)
    missing_skills: list[dict[str, Any]] = field(default_factory=list)
    blocked_or_stale_skills: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "generation": self.generation,
            "compaction_count": self.compaction_count,
            "recovered_at": self.recovered_at,
            "skills_to_reexpose": list(self.skills_to_reexpose),
            "directives": list(self.directives),
            "native_sources_seen": list(self.native_sources_seen),
            "verified_skills": list(self.verified_skills),
            "missing_skills": list(self.missing_skills),
            "blocked_or_stale_skills": list(self.blocked_or_stale_skills),
        }


class SessionStateStore:
    """Atomic JSON store for per-session state (write temp + os.replace)."""

    def __init__(self, state_dir: Path | str) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def _session_path(self, session_id: str) -> Path:
        safe = _sanitize_session_id(session_id)
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:10]
        return self.state_dir / f"{safe}_{digest}.json"

    @contextmanager
    def _session_lock(
        self,
        session_id: str,
        timeout_sec: float = 5.0,
        stale_sec: float = 30.0,
    ) -> Iterator[None]:
        """Lightweight cross-process lockfile around read-modify-write session updates."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        target = self._session_path(session_id)
        lock_path = self.state_dir / f"{target.stem}.lock"
        deadline = time.monotonic() + timeout_sec
        acquired = False

        while not acquired:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                finally:
                    os.close(fd)
                acquired = True
            except FileExistsError:
                try:
                    st = lock_path.stat()
                    if (time.time() - st.st_mtime) > stale_sec:
                        try:
                            lock_path.unlink()
                        except FileNotFoundError:
                            pass
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for session lock: {lock_path}")
                time.sleep(0.02)

        try:
            yield
        finally:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass

    def load(self, session_id: str) -> SessionState:
        """Load session state from disk, or return a fresh SessionState(generation=0)."""
        path = self._session_path(session_id)
        if not path.exists():
            return SessionState(session_id=session_id, generation=0)
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return SessionState.from_dict(data)

    def save(self, state: SessionState) -> SessionState:
        """Atomically persist session state, incrementing generation monotonically."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        next_gen = int(state.generation) + 1
        updated = SessionState(
            session_id=state.session_id,
            generation=next_gen,
            updated_at=utc_now_iso(),
            directives=list(state.directives),
            loaded_skills=list(state.loaded_skills),
            native_sources_seen=[
                _normalize_native_fingerprint(x) for x in state.native_sources_seen
            ],
            compaction_count=int(state.compaction_count),
            parent_session_id=state.parent_session_id,
            project_id=state.project_id,
            profile_id=state.profile_id,
        )
        target = self._session_path(state.session_id)
        payload = json.dumps(updated.to_dict(), indent=2, ensure_ascii=False)

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.stem}.",
            suffix=".tmp",
            dir=str(self.state_dir),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise
        return updated

    def record_loaded_skills(
        self,
        session_id: str,
        loaded_skills: Sequence[Any],
        directives: Sequence[dict[str, Any]] | None = None,
        native_sources_seen: Sequence[dict[str, Any] | str] | None = None,
    ) -> SessionState:
        """Upsert loaded skills, directives, and native source fingerprints atomically."""
        session_id = validate_session_id(session_id)
        with self._session_lock(session_id):
            state = self.load(session_id)
            by_id: dict[str, dict[str, Any]] = {
                str(item["skill_id"]): dict(item)
                for item in state.loaded_skills
                if isinstance(item, dict) and "skill_id" in item
            }
            now = utc_now_iso()
            for sk in loaded_skills:
                if isinstance(sk, dict):
                    sid = str(sk["skill_id"])
                    ver = str(sk["version"])
                    chash = str(sk.get("content_hash") or "")
                    mods = list(sk.get("loaded_modules") or [])
                    loaded_at = str(sk.get("loaded_at") or now)
                else:
                    sid = str(sk.skill_id)
                    ver = str(sk.version)
                    chash = str(sk.content_hash)
                    mods = [
                        f"{m.relative_path}#{m.heading}" if hasattr(m, "relative_path") else str(m)
                        for m in getattr(sk, "loaded_modules", [])
                    ]
                    loaded_at = now
                by_id[sid] = {
                    "skill_id": sid,
                    "version": ver,
                    "content_hash": chash,
                    "loaded_modules": mods,
                    "loaded_at": loaded_at,
                }

            state.loaded_skills = list(by_id.values())

            if directives is not None:
                state.directives = [dict(d) for d in directives]

            if native_sources_seen is not None:
                seen_by_fp: dict[tuple[str, str], dict[str, Any]] = {
                    (str(x["source_id"]), str(x["sha256"])): x
                    for x in state.native_sources_seen
                }
                for raw_entry in native_sources_seen:
                    fp = _normalize_native_fingerprint(raw_entry)
                    seen_by_fp[(fp["source_id"], fp["sha256"])] = fp
                state.native_sources_seen = list(seen_by_fp.values())

            return self.save(state)

    def set_directives(
        self,
        session_id: str,
        directives: Sequence[dict[str, Any]],
    ) -> SessionState:
        """Persist active directives separately from GPA/catalog cache (ADR-011)."""
        session_id = validate_session_id(session_id)
        with self._session_lock(session_id):
            state = self.load(session_id)
            state.directives = [dict(d) for d in directives]
            return self.save(state)

    def record_prompt_directives(
        self,
        session_id: str,
        prompt: str,
    ) -> SessionState:
        """Extract explicit constraints from a user prompt and merge them into session directives."""
        session_id = validate_session_id(session_id)
        extracted = extract_session_directives(prompt)
        if not extracted:
            return self.load(session_id)
        with self._session_lock(session_id):
            state = self.load(session_id)
            existing_hashes = {
                str(d.get("directive_hash"))
                for d in state.directives
                if isinstance(d, dict) and d.get("directive_hash")
            }
            merged = list(state.directives)
            changed = False
            for item in extracted:
                if item["directive_hash"] not in existing_hashes:
                    merged.append(item)
                    existing_hashes.add(item["directive_hash"])
                    changed = True
            if not changed:
                return state
            state.directives = merged
            return self.save(state)

    def record_native_source(
        self,
        session_id: str,
        source_id: str,
        sha256: str,
    ) -> SessionState:
        """Record a native source fingerprint without storing its body."""
        return self.record_loaded_skills(
            session_id=session_id,
            loaded_skills=(),
            native_sources_seen=[{"source_id": source_id, "sha256": sha256}],
        )

    def sync_policy_fingerprints(
        self,
        session_id: str,
        fingerprints: Mapping[str, str],
    ) -> SessionState:
        """Atomically replace all `policy:*` entries in native_sources_seen."""
        session_id = validate_session_id(session_id)
        with self._session_lock(session_id):
            state = self.load(session_id)
            now = utc_now_iso()
            preserved = [
                x
                for x in state.native_sources_seen
                if not str(x.get("source_id") or "").startswith("policy:")
            ]
            policy_entries = [
                {
                    "source_id": f"policy:{rel_key}",
                    "sha256": str(sha256),
                    "seen_at": now,
                }
                for rel_key, sha256 in sorted(fingerprints.items())
            ]
            state.native_sources_seen = preserved + policy_entries
            return self.save(state)

    def fork_subagent_session(
        self,
        parent_session_id: str,
        child_session_id: str,
        *,
        inherit_directives: bool = True,
        inherit_loaded_skills: bool = False,
        allowed_scopes: Sequence[Scope | str] | None = None,
        project_id: str | None = None,
        profile_id: str | None = None,
    ) -> SessionState:
        """Fork an isolated child session from a parent session with explicit inheritance rules."""
        parent_sid = validate_session_id(parent_session_id)
        child_sid = validate_session_id(child_session_id)
        if child_sid == parent_sid:
            raise SessionIdentityError("child_session_id must differ from parent_session_id")

        parent_state = self.load(parent_sid)

        copied_directives: list[dict[str, Any]] = []
        if inherit_directives:
            allowed_scope_set = (
                {
                    s.value if isinstance(s, Scope) else str(s).lower()
                    for s in allowed_scopes
                }
                if allowed_scopes is not None
                else None
            )
            for d in parent_state.directives:
                if not isinstance(d, dict):
                    continue
                if d.get("inheritable") is False:
                    continue
                if allowed_scope_set is not None:
                    d_scope = str(d.get("scope") or Scope.GLOBAL.value).lower()
                    if d_scope not in allowed_scope_set:
                        continue
                copied_directives.append(copy.deepcopy(d))

        copied_skills: list[dict[str, Any]] = (
            copy.deepcopy(parent_state.loaded_skills) if inherit_loaded_skills else []
        )

        with self._session_lock(child_sid):
            child_state = SessionState(
                session_id=child_sid,
                generation=0,
                directives=copied_directives,
                loaded_skills=copied_skills,
                native_sources_seen=[],
                compaction_count=0,
                parent_session_id=parent_sid,
                project_id=project_id if project_id is not None else parent_state.project_id,
                profile_id=profile_id,
            )
            return self.save(child_state)

    def record_compaction_and_recover(self, session_id: str) -> RecoveryPlan:
        """Increment compaction_count & generation, returning a compact RecoveryPlan."""
        session_id = validate_session_id(session_id)
        with self._session_lock(session_id):
            state = self.load(session_id)
            state.compaction_count = int(state.compaction_count) + 1
            saved = self.save(state)

            skills_to_reexpose = [
                {
                    "skill_id": str(s["skill_id"]),
                    "version": str(s["version"]),
                    "content_hash": str(s.get("content_hash") or ""),
                    "loaded_modules": list(s.get("loaded_modules") or []),
                }
                for s in saved.loaded_skills
            ]
            return RecoveryPlan(
                session_id=saved.session_id,
                generation=saved.generation,
                compaction_count=saved.compaction_count,
                recovered_at=saved.updated_at,
                skills_to_reexpose=skills_to_reexpose,
                directives=list(saved.directives),
                native_sources_seen=list(saved.native_sources_seen),
            )


class TraceLogger:
    """Append-only JSONL trace logger separating delivery_evidence and compliance_evidence."""

    def __init__(self, trace_path: Path | str) -> None:
        self.trace_path = Path(trace_path)
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)

    def log_event(
        self,
        *,
        session_id: str,
        generation: int,
        stage: TraceStage | str,
        skill_id: str,
        version: str = "",
        sha256: str = "",
        delivery_evidence: dict[str, Any] | None = None,
        compliance_evidence: dict[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """Append a single privacy-safe trace event to trace.jsonl."""
        stage_val = stage.value if isinstance(stage, TraceStage) else str(stage)
        is_applied = stage_val == TraceStage.APPLIED.value

        clean_delivery = (
            _strip_private_bodies(delivery_evidence)
            if delivery_evidence is not None
            else ({} if not is_applied else None)
        )
        clean_compliance = (
            _strip_private_bodies(compliance_evidence)
            if compliance_evidence is not None
            else ({} if is_applied else None)
        )

        record: dict[str, Any] = {
            "trace_id": trace_id or uuid.uuid4().hex,
            "timestamp": utc_now_iso(),
            "session_id": str(session_id),
            "generation": int(generation),
            "stage": stage_val,
            "skill_id": str(skill_id),
            "version": str(version),
            "sha256": str(sha256),
            "evidence_type": "compliance_evidence" if is_applied else "delivery_evidence",
            "delivery_evidence": clean_delivery,
            "compliance_evidence": clean_compliance,
        }

        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self.trace_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
        return record

    def read_events(
        self,
        session_id: str | None = None,
        stage: TraceStage | str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Read trace events from trace.jsonl with optional filtering."""
        if not self.trace_path.exists():
            return []
        stage_val = stage.value if isinstance(stage, TraceStage) else stage
        events: list[dict[str, Any]] = []
        with self.trace_path.open("r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                ev = json.loads(line)
                if session_id is not None and ev.get("session_id") != session_id:
                    continue
                if stage_val is not None and ev.get("stage") != stage_val:
                    continue
                events.append(ev)
        if limit is not None and limit >= 0:
            return events[-limit:]
        return events
