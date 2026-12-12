"""Model 2 bridge: Hermes proposes skills/overlays into the AIR staging lifecycle.

This module is strictly READ-ONLY with respect to Hermes directories, ledgers,
and manifests. Proposals are never auto-activated into AIR canon; they are
always imported into ``SkillState.STAGED`` via ``TrustProfileKind.HERMES_PROPOSALS``.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .models import SkillState, utc_now_iso
from .parser import SkillParseError, compute_dir_hash, parse_skill_dir, parse_yaml_frontmatter
from .registry import SkillNotFoundError, SkillsRegistry
from .relations import DerivedLineageStore, TransformationOp
from .trust import TrustAssessment, TrustPolicyEngine, TrustProfileKind

_VALID_PROPOSAL_KINDS = frozenset({"new_authored", "bundled_overlay", "derived_update"})
_VALID_PROVENANCE_STATUSES = frozenset({"verified_ledger", "unknown_provenance"})
_DERIVED_SOURCE_KEYS = ("universal_source", "derived_from", "upstream_source", "upstream")


def _is_reparse_or_symlink(path: Path, root_resolved: Path) -> bool:
    """Return True if *path* is a symlink, Windows junction/reparse point, or escapes root."""
    if path.is_symlink():
        return True
    try:
        lstat_res = os.lstat(path)
    except OSError:
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    attrs = getattr(lstat_res, "st_file_attributes", 0)
    if reparse_flag and (attrs & reparse_flag):
        return True
    try:
        resolved = path.resolve()
    except OSError:
        return True
    return not resolved.is_relative_to(root_resolved)


def _compute_fallback_dir_hash(skill_dir: Path) -> str:
    """Deterministic SHA-256 over regular files inside *skill_dir* without symlink escape."""
    root_resolved = skill_dir.resolve()
    files: list[tuple[str, Path]] = []
    for root, dirs, filenames in os.walk(skill_dir, followlinks=False):
        root_path = Path(root)
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".") and not _is_reparse_or_symlink(root_path / d, root_resolved)
        )
        for fname in sorted(filenames):
            fpath = root_path / fname
            if _is_reparse_or_symlink(fpath, root_resolved):
                continue
            rel = fpath.resolve().relative_to(root_resolved).as_posix()
            files.append((rel, fpath))
    files.sort(key=lambda item: item[0])
    hasher = hashlib.sha256()
    for rel_posix, abs_path in files:
        hasher.update(rel_posix.encode("utf-8"))
        hasher.update(b"\x00")
        with abs_path.open("rb") as handle:
            while chunk := handle.read(65536):
                hasher.update(chunk)
        hasher.update(b"\x00")
    return hasher.hexdigest()


def _parse_bundled_manifest(manifest_path: Path | None) -> dict[str, str]:
    """Parse Hermes `.bundled_manifest` (`<skill_name>:<md5>`) read-only."""
    if manifest_path is None or not manifest_path.is_file():
        return {}
    entries: dict[str, str] = {}
    for raw_line in manifest_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        skill_name, md5_hex = line.split(":", 1)
        skill_name = skill_name.strip()
        md5_hex = md5_hex.strip().lower()
        if skill_name and md5_hex:
            entries[skill_name] = md5_hex
    return entries


def _parse_curator_ledger(ledger_path: Path | None) -> dict[str, dict[str, Any]]:
    """Aggregate `.curator_ledger.jsonl` events by skill name (strictly read-only)."""
    if ledger_path is None or not ledger_path.is_file():
        return {}
    stats: dict[str, dict[str, Any]] = {}
    with ledger_path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            skill_name = str(event.get("skill") or "").strip()
            if not skill_name:
                continue
            entry = stats.setdefault(
                skill_name,
                {"count": 0, "last_ts": None, "actions": set()},
            )
            entry["count"] += 1
            ts = event.get("ts")
            if isinstance(ts, str) and ts.strip():
                if entry["last_ts"] is None or ts > entry["last_ts"]:
                    entry["last_ts"] = ts
            action = str(event.get("action") or "").strip().lower()
            if action:
                entry["actions"].add(action)
    return stats


def _build_proposal_id(hermes_profile: str, skill_id: str, content_hash: str) -> str:
    payload = f"{hermes_profile}:{skill_id}:{content_hash}".encode("utf-8")
    return f"hermes-{hashlib.sha256(payload).hexdigest()[:16]}"


@dataclass(frozen=True)
class HermesSkillProposal:
    """A read-only proposal discovered in a Hermes profile for AIR staging."""

    proposal_id: str
    skill_id: str
    hermes_profile: str
    source_path: Path
    content_hash: str
    proposal_kind: str
    ledger_event_count: int
    last_ledger_ts: str | None
    provenance_status: str
    trust_assessment: TrustAssessment

    def __post_init__(self) -> None:
        if not self.proposal_id or not self.skill_id or not self.hermes_profile:
            raise ValueError("proposal_id, skill_id, and hermes_profile must be non-empty")
        if self.proposal_kind not in _VALID_PROPOSAL_KINDS:
            raise ValueError(
                f"Invalid proposal_kind {self.proposal_kind!r}; expected one of {sorted(_VALID_PROPOSAL_KINDS)}"
            )
        if self.provenance_status not in _VALID_PROVENANCE_STATUSES:
            raise ValueError(
                f"Invalid provenance_status {self.provenance_status!r}; "
                f"expected one of {sorted(_VALID_PROVENANCE_STATUSES)}"
            )
        if self.ledger_event_count < 0:
            raise ValueError("ledger_event_count must be >= 0")
        if self.trust_assessment.mutation_authority != "proposal_only":
            raise ValueError("HermesSkillProposal trust_assessment.mutation_authority must be 'proposal_only'")
        if self.trust_assessment.security_status != "unscanned":
            raise ValueError("HermesSkillProposal trust_assessment.security_status must be 'unscanned'")
        if self.trust_assessment.functional_validity != "unverified":
            raise ValueError("HermesSkillProposal trust_assessment.functional_validity must be 'unverified'")
        expected_verified = self.provenance_status == "verified_ledger"
        if self.trust_assessment.provenance_verified != expected_verified:
            raise ValueError(
                "trust_assessment.provenance_verified must match provenance_status == 'verified_ledger'"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "skill_id": self.skill_id,
            "hermes_profile": self.hermes_profile,
            "source_path": str(self.source_path),
            "content_hash": self.content_hash,
            "proposal_kind": self.proposal_kind,
            "ledger_event_count": self.ledger_event_count,
            "last_ledger_ts": self.last_ledger_ts,
            "provenance_status": self.provenance_status,
            "trust_assessment": asdict(self.trust_assessment),
        }


class HermesProposalBridge:
    """Bridge implementing Model 2: Hermes proposes into AIR staging lifecycle."""

    def scan_hermes_profile(
        self,
        profile_skills_dir: Path | str,
        profile_name: str,
        *,
        bundled_manifest_path: Path | None = None,
    ) -> list[HermesSkillProposal]:
        """Strictly read-only scan of a Hermes profile's skills directory.

        Never attributes provenance by file mtime: ``provenance_status`` is
        ``"verified_ledger"`` only when actual ``.curator_ledger.jsonl`` events
        exist for that skill, otherwise ``"unknown_provenance"``.
        """
        skills_root = Path(profile_skills_dir)
        if not skills_root.exists() or not skills_root.is_dir():
            return []

        root_resolved = skills_root.resolve()
        manifest_file = (
            Path(bundled_manifest_path) if bundled_manifest_path is not None else skills_root / ".bundled_manifest"
        )
        bundled_manifest = _parse_bundled_manifest(manifest_file)
        ledger_stats = _parse_curator_ledger(skills_root / ".curator_ledger.jsonl")

        skill_dirs: list[Path] = []
        for current_root, dirs, files in os.walk(skills_root, followlinks=False):
            current_path = Path(current_root)
            dirs[:] = sorted(
                d
                for d in dirs
                if not d.startswith(".") and not _is_reparse_or_symlink(current_path / d, root_resolved)
            )
            if current_path != skills_root and "SKILL.md" in files:
                skill_md_path = current_path / "SKILL.md"
                if not _is_reparse_or_symlink(skill_md_path, root_resolved):
                    skill_dirs.append(current_path)
                    # Do not descend into sub-directories of a skill package.
                    dirs[:] = []

        proposals: list[HermesSkillProposal] = []
        for skill_dir in sorted(skill_dirs, key=lambda p: p.relative_to(skills_root).as_posix()):
            rel_dir = skill_dir.relative_to(skills_root).as_posix()
            skill_md_path = skill_dir / "SKILL.md"
            raw_skill_md = skill_md_path.read_text(encoding="utf-8", errors="replace")
            frontmatter, _ = parse_yaml_frontmatter(raw_skill_md)

            try:
                content_hash, _ = compute_dir_hash(skill_dir)
            except SkillParseError:
                content_hash = _compute_fallback_dir_hash(skill_dir)

            skill_id = str(frontmatter.get("skill_id") or "").strip() or skill_dir.name
            dir_name = skill_dir.name

            # Match ledger events by explicit skill_id, directory name, or relative path.
            ledger_info = (
                ledger_stats.get(skill_id)
                or ledger_stats.get(dir_name)
                or ledger_stats.get(rel_dir)
                or {"count": 0, "last_ts": None, "actions": set()}
            )
            event_count = int(ledger_info["count"])
            last_ledger_ts: str | None = ledger_info["last_ts"]
            ledger_actions: set[str] = set(ledger_info["actions"])

            # Check bundled manifest membership and local modification.
            bundled_md5 = bundled_manifest.get(skill_id) or bundled_manifest.get(dir_name)
            if bundled_md5 is not None:
                current_md5 = hashlib.md5(skill_md_path.read_bytes()).hexdigest().lower()
                is_modified_bundled = (current_md5 != bundled_md5) or bool(
                    ledger_actions & {"patch", "write_file", "create"}
                )
                if not is_modified_bundled:
                    continue
                proposal_kind = "bundled_overlay"
            elif any(str(frontmatter.get(k) or "").strip() for k in _DERIVED_SOURCE_KEYS):
                proposal_kind = "derived_update"
            else:
                proposal_kind = "new_authored"

            provenance_status = "verified_ledger" if event_count > 0 else "unknown_provenance"
            trust_assessment = TrustAssessment(
                provenance_verified=(provenance_status == "verified_ledger"),
                mutation_authority="proposal_only",
                security_status="unscanned",
                functional_validity="unverified",
            )
            proposals.append(
                HermesSkillProposal(
                    proposal_id=_build_proposal_id(profile_name, skill_id, content_hash),
                    skill_id=skill_id,
                    hermes_profile=profile_name,
                    source_path=skill_dir,
                    content_hash=content_hash,
                    proposal_kind=proposal_kind,
                    ledger_event_count=event_count,
                    last_ledger_ts=last_ledger_ts,
                    provenance_status=provenance_status,
                    trust_assessment=trust_assessment,
                )
            )

        return proposals

    def stage_proposal_into_air(
        self,
        proposal: HermesSkillProposal,
        registry: SkillsRegistry,
        *,
        lineage_store: DerivedLineageStore | None = None,
        run_security_scan: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Stage a Hermes proposal into AIR registry (NEVER auto-activates).

        Enforces Model 2 via ``TrustPolicyEngine.can_auto_activate`` and imports
        with ``activate=False`` into ``SkillState.STAGED``.
        """
        try:
            registry.get_skill(proposal.skill_id, active_only=False)
            is_new_skill = False
        except SkillNotFoundError:
            is_new_skill = True

        allowed, policy_reason = TrustPolicyEngine.can_auto_activate(
            TrustProfileKind.HERMES_PROPOSALS,
            proposal.trust_assessment,
            is_new_skill=is_new_skill,
        )
        if allowed:
            raise PermissionError(
                f"Model 2 invariant violation: auto-activation must be forbidden for Hermes proposals ({policy_reason})"
            )

        pkg = parse_skill_dir(proposal.source_path)
        target_version = pkg.version
        try:
            existing_ver = registry.get_skill(
                proposal.skill_id, version=target_version, active_only=False
            )
            if existing_ver.content_hash != pkg.content_hash:
                target_version = f"{pkg.version}-hermes.{proposal.content_hash[:8]}"
        except SkillNotFoundError:
            pass

        hermes_provenance: dict[str, Any] = {
            "proposal_id": proposal.proposal_id,
            "hermes_profile": proposal.hermes_profile,
            "ledger_event_count": proposal.ledger_event_count,
            "last_ledger_ts": proposal.last_ledger_ts,
            "provenance_status": proposal.provenance_status,
            "source_path": str(proposal.source_path),
            "proposal_kind": proposal.proposal_kind,
            "trust_assessment": asdict(proposal.trust_assessment),
            "trust_profile": TrustProfileKind.HERMES_PROPOSALS.value,
            "auto_activation_allowed": allowed,
            "policy_reason": policy_reason,
        }

        import_result = registry.import_skill(
            source_dir=proposal.source_path,
            skill_id=proposal.skill_id,
            version=target_version,
            source_uri=f"hermes://{proposal.hermes_profile}/{proposal.skill_id}",
            run_security_scan=run_security_scan,
            dry_run=dry_run,
            activate=False,
            actor=f"hermes_bridge:{proposal.hermes_profile}",
        )

        if not dry_run:
            with registry._connect() as conn:
                row = conn.execute(
                    "SELECT provenance_json FROM skill_versions WHERE skill_id = ? AND version = ?",
                    (proposal.skill_id, target_version),
                ).fetchone()
                if row is not None:
                    merged = json.loads(row["provenance_json"])
                    merged.update(hermes_provenance)
                    conn.execute(
                        "UPDATE skill_versions SET provenance_json = ? WHERE skill_id = ? AND version = ?",
                        (json.dumps(merged, ensure_ascii=False), proposal.skill_id, target_version),
                    )

        lineage_status: str | None = None
        if lineage_store is not None and not dry_run:
            lineage_status = self._record_staged_lineage(
                lineage_store=lineage_store,
                proposal=proposal,
                version=target_version,
            )

        return {
            **import_result,
            "proposal_id": proposal.proposal_id,
            "target_state": SkillState.STAGED.value,
            "auto_activation_allowed": False,
            "policy_reason": policy_reason,
            "provenance": hermes_provenance,
            "lineage_status": lineage_status,
        }

    def _record_staged_lineage(
        self,
        *,
        lineage_store: DerivedLineageStore,
        proposal: HermesSkillProposal,
        version: str,
    ) -> str:
        """Record a staged_conflict lineage entry without mutating active_revision."""
        existing = lineage_store.get_derived_artifact(proposal.skill_id)
        staged_rev = f"staged:{proposal.hermes_profile}:{proposal.content_hash[:12]}"
        conflict_reason = (
            f"HERMES_PROPOSAL_STAGED: {proposal.proposal_kind} from profile "
            f"{proposal.hermes_profile!r} ({proposal.provenance_status})"
        )

        if existing is None:
            op = (
                TransformationOp.EXTRACT
                if proposal.proposal_kind == "new_authored"
                else TransformationOp.REPAIR
            )
            lineage_store.record_transformation(
                derived_id=proposal.skill_id,
                version=version,
                op=op,
                source_hashes={f"hermes:{proposal.hermes_profile}:{proposal.skill_id}": proposal.content_hash},
                patch_intents=[
                    {
                        "proposal_id": proposal.proposal_id,
                        "proposal_kind": proposal.proposal_kind,
                        "hermes_profile": proposal.hermes_profile,
                        "provenance_status": proposal.provenance_status,
                        "ledger_event_count": proposal.ledger_event_count,
                    }
                ],
                active_revision="",
                status="staged_conflict",
            )
            with lineage_store._connect() as conn:
                conn.execute(
                    """
                    UPDATE derived_artifacts
                    SET staged_revision = ?, conflict_reason = ?, updated_at = ?
                    WHERE derived_id = ?
                    """,
                    (staged_rev, conflict_reason, utc_now_iso(), proposal.skill_id),
                )
            return "staged_conflict"

        if proposal.skill_id in existing.source_hashes:
            old_hash = existing.source_hashes[proposal.skill_id]
            if old_hash != proposal.content_hash:
                lineage_store.reconcile_upstream_update(
                    source_skill_id=proposal.skill_id,
                    old_hash=old_hash,
                    new_hash=proposal.content_hash,
                )
                return "staged_conflict"

        with lineage_store._connect() as conn:
            conn.execute(
                """
                UPDATE derived_artifacts
                SET status = 'staged_conflict',
                    staged_revision = ?,
                    conflict_reason = ?,
                    updated_at = ?
                WHERE derived_id = ?
                """,
                (staged_rev, conflict_reason, utc_now_iso(), proposal.skill_id),
            )
        return "staged_conflict"
