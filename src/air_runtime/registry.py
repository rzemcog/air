"""SQLite-backed Skills Registry with immutable snapshots, security gate, overlays, lifecycle, and rollback."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator, Sequence

from .enrichment import EnrichedMetadata, enrich_skill_deterministic

from .models import (
    LifecycleEvent,
    Scope,
    SecurityScanResult,
    SkillModule,
    SkillOverlay,
    SkillPackage,
    SkillState,
    utc_now_iso,
)
from .parser import SkillParseError, parse_skill_dir

DEFAULT_SKILLSPECTOR_PATH = Path(r"C:\Users\EgL\.local\bin\skillspector.exe")


class SkillNotFoundError(LookupError):
    """Raised when a requested skill or version is not in the registry."""


class PinnedSkillError(ValueError):
    """Raised when attempting to archive or deactivate a pinned skill."""


class SecurityGateError(RuntimeError):
    """Raised when a skill fails the security gate for activation."""


def _validate_identifier(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid {label}: {value!r}")
    return cleaned


def _severity_rank(severity: str) -> int:
    order = {
        "NONE": 0,
        "INFO": 1,
        "LOW": 2,
        "MEDIUM": 3,
        "HIGH": 4,
        "CRITICAL": 5,
    }
    return order.get(severity.strip().upper(), 0)


def _extract_skillspector_summary(report: dict[str, Any]) -> tuple[str, str, int]:
    """Extract (verdict, max_severity, findings_count) from a SkillSpector JSON report."""
    findings = report.get("findings")
    if isinstance(findings, list):
        findings_count = len(findings)
        max_sev = "NONE"
        for item in findings:
            if isinstance(item, dict):
                sev = str(item.get("severity") or item.get("level") or "LOW").upper()
                if _severity_rank(sev) > _severity_rank(max_sev):
                    max_sev = sev
    else:
        findings_count = int(report.get("findings_count", 0) or 0)
        max_sev = str(report.get("max_severity") or report.get("severity") or "NONE").upper()

    verdict = str(report.get("verdict") or report.get("status") or "").strip().upper()
    if not verdict:
        if max_sev == "CRITICAL":
            verdict = "BLOCKED"
        elif findings_count > 0:
            verdict = "WARN"
        else:
            verdict = "PASS"
    return verdict, max_sev, findings_count


class SkillsRegistry:
    """Persistent SQLite + immutable filesystem snapshot registry for Agent Skills."""

    def __init__(self, root_dir: Path | str, require_security_scan: bool = False) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.require_security_scan = bool(require_security_scan)
        self.snapshots_dir = self.root_dir / "snapshots"
        self.db_path = self.root_dir / "registry.sqlite"
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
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
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS skill_versions (
                    skill_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    snapshot_path TEXT NOT NULL,
                    source_uri TEXT NOT NULL DEFAULT '',
                    license_id TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    body TEXT NOT NULL,
                    triggers_json TEXT NOT NULL DEFAULT '[]',
                    exclusions_json TEXT NOT NULL DEFAULT '[]',
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    dependencies_json TEXT NOT NULL DEFAULT '[]',
                    conflicts_json TEXT NOT NULL DEFAULT '[]',
                    modules_json TEXT NOT NULL DEFAULT '[]',
                    scripts_json TEXT NOT NULL DEFAULT '[]',
                    assets_json TEXT NOT NULL DEFAULT '[]',
                    state TEXT NOT NULL DEFAULT 'staged',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    provenance_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (skill_id, version)
                );

                CREATE TABLE IF NOT EXISTS active_versions (
                    skill_id TEXT PRIMARY KEY,
                    active_version TEXT NOT NULL,
                    previous_version TEXT,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (skill_id, active_version)
                        REFERENCES skill_versions(skill_id, version)
                );

                CREATE TABLE IF NOT EXISTS overlays (
                    overlay_id TEXT PRIMARY KEY,
                    skill_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    scope_target TEXT,
                    extra_aliases_json TEXT NOT NULL DEFAULT '[]',
                    extra_exclusions_json TEXT NOT NULL DEFAULT '[]',
                    extra_instructions TEXT NOT NULL DEFAULT '',
                    disabled INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS lifecycle_log (
                    event_id TEXT PRIMARY KEY,
                    skill_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    actor TEXT NOT NULL DEFAULT 'system',
                    created_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS security_scans (
                    scan_id TEXT PRIMARY KEY,
                    skill_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    scanner TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    max_severity TEXT NOT NULL,
                    findings_count INTEGER NOT NULL DEFAULT 0,
                    raw_report_json TEXT NOT NULL DEFAULT '{}',
                    reviewed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (skill_id, version)
                        REFERENCES skill_versions(skill_id, version)
                );

                CREATE TABLE IF NOT EXISTS rolled_back_hashes (
                    skill_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    rolled_back_version TEXT NOT NULL,
                    rolled_back_at TEXT NOT NULL,
                    PRIMARY KEY (skill_id, content_hash)
                );

                CREATE TABLE IF NOT EXISTS enriched_metadata (
                    skill_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    enriched_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (skill_id, version)
                );
                """
            )
            overlay_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(overlays)").fetchall()
            }
            if "scope_target" not in overlay_cols:
                conn.execute("ALTER TABLE overlays ADD COLUMN scope_target TEXT")

    def _row_to_skill_package(self, row: sqlite3.Row) -> SkillPackage:
        raw_modules = json.loads(row["modules_json"])
        modules = [
            SkillModule(
                relative_path=m["relative_path"],
                heading=m["heading"],
                byte_size=int(m["byte_size"]),
                content_hash=m["content_hash"],
                text=m["text"],
            )
            for m in raw_modules
        ]
        provenance = json.loads(row["provenance_json"])
        provenance.setdefault("snapshot_path", row["snapshot_path"])
        provenance.setdefault("created_at", row["created_at"])
        return SkillPackage(
            skill_id=row["skill_id"],
            version=row["version"],
            content_hash=row["content_hash"],
            source_uri=row["source_uri"],
            license_id=row["license_id"],
            name=row["name"],
            description=row["description"],
            body=row["body"],
            triggers=json.loads(row["triggers_json"]),
            exclusions=json.loads(row["exclusions_json"]),
            aliases_ru_en=json.loads(row["aliases_json"]),
            dependencies=json.loads(row["dependencies_json"]),
            conflicts_with=json.loads(row["conflicts_json"]),
            modules=modules,
            scripts=json.loads(row["scripts_json"]),
            assets=json.loads(row["assets_json"]),
            state=SkillState(row["state"]),
            pinned=bool(row["pinned"]),
            provenance=provenance,
        )

    def _record_lifecycle(
        self,
        conn: sqlite3.Connection,
        skill_id: str,
        version: str,
        from_state: SkillState | None,
        to_state: SkillState,
        action: str,
        reason: str = "",
        actor: str = "system",
        metadata: dict[str, Any] | None = None,
    ) -> LifecycleEvent:
        event = LifecycleEvent(
            event_id=uuid.uuid4().hex,
            skill_id=skill_id,
            version=version,
            from_state=from_state,
            to_state=to_state,
            action=action,
            reason=reason,
            actor=actor,
            metadata=metadata or {},
        )
        conn.execute(
            """
            INSERT INTO lifecycle_log (
                event_id, skill_id, version, from_state, to_state,
                action, reason, actor, created_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.skill_id,
                event.version,
                event.from_state.value if event.from_state else None,
                event.to_state.value,
                event.action,
                event.reason,
                event.actor,
                event.created_at,
                json.dumps(event.metadata, ensure_ascii=False),
            ),
        )
        return event

    def _run_skillspector(
        self, target_dir: Path, skillspector_path: Path | str | None
    ) -> tuple[str, str, int, dict[str, Any]]:
        exe = Path(skillspector_path) if skillspector_path else DEFAULT_SKILLSPECTOR_PATH
        if not exe.exists():
            raise FileNotFoundError(f"SkillSpector executable not found: {exe}")

        proc = subprocess.run(
            [str(exe), "scan", str(target_dir), "--no-llm", "--format", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        raw_out = (proc.stdout or "").strip()
        report: dict[str, Any]
        if raw_out:
            try:
                report = json.loads(raw_out)
            except json.JSONDecodeError:
                report = {
                    "returncode": proc.returncode,
                    "stdout": raw_out,
                    "stderr": (proc.stderr or "").strip(),
                }
        else:
            report = {
                "returncode": proc.returncode,
                "stdout": "",
                "stderr": (proc.stderr or "").strip(),
            }

        verdict, max_sev, findings_count = _extract_skillspector_summary(report)
        if proc.returncode != 0 and max_sev == "NONE" and findings_count == 0:
            verdict = "ERROR"
        return verdict, max_sev, findings_count, report

    def _check_security_gate(
        self,
        conn: sqlite3.Connection,
        skill_id: str,
        version: str,
        allow_security_override: bool,
        content_hash: str | None = None,
        require_security_scan: bool | None = None,
    ) -> None:
        effective_require = (
            self.require_security_scan
            if require_security_scan is None
            else bool(require_security_scan)
        )
        if content_hash is None:
            ver_row = conn.execute(
                "SELECT content_hash FROM skill_versions WHERE skill_id = ? AND version = ?",
                (skill_id, version),
            ).fetchone()
            if ver_row is not None:
                content_hash = str(ver_row["content_hash"])

        if content_hash is not None:
            row = conn.execute(
                """
                SELECT verdict, max_severity, reviewed
                FROM security_scans
                WHERE skill_id = ? AND version = ? AND content_hash = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (skill_id, version, content_hash),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT verdict, max_severity, reviewed
                FROM security_scans
                WHERE skill_id = ? AND version = ?
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (skill_id, version),
            ).fetchone()

        if row is None:
            if effective_require and not allow_security_override:
                raise SecurityGateError(
                    f"Activation blocked for {skill_id}@{version}: "
                    "no passing security scan record for this content_hash"
                )
            return

        verdict = str(row["verdict"]).upper()
        max_sev = str(row["max_severity"]).upper()
        reviewed = bool(row["reviewed"])
        if max_sev == "CRITICAL" and not reviewed and not allow_security_override:
            raise SecurityGateError(
                f"Activation blocked for {skill_id}@{version}: "
                "unreviewed CRITICAL security finding"
            )
        if effective_require and not allow_security_override:
            if verdict not in ("PASS", "WARN") and not reviewed:
                raise SecurityGateError(
                    f"Activation blocked for {skill_id}@{version}: "
                    f"security scan did not pass (verdict={verdict}, max_severity={max_sev})"
                )

    def import_skill(
        self,
        source_dir: Path | str,
        skill_id: str | None = None,
        version: str | None = None,
        source_uri: str = "",
        license_id: str = "",
        run_security_scan: bool = False,
        skillspector_path: Path | str | None = None,
        dry_run: bool = False,
        activate: bool = False,
        allow_security_override: bool = False,
        require_security_scan: bool | None = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        """Parse, snapshot, optionally security-scan, and stage (or activate) a skill."""
        src_path = Path(source_dir)
        pkg = parse_skill_dir(src_path)

        resolved_skill_id = _validate_identifier(skill_id or pkg.skill_id, "skill_id")
        resolved_version = _validate_identifier(version or pkg.version, "version")
        resolved_license = license_id or pkg.license_id
        resolved_source_uri = source_uri or str(src_path.resolve())
        effective_require = (
            self.require_security_scan
            if require_security_scan is None
            else bool(require_security_scan)
        )

        hash12 = pkg.content_hash[:12]
        snapshot_dir = self.snapshots_dir / resolved_skill_id / f"{resolved_version}_{hash12}"

        scan_summary: dict[str, Any] | None = None
        if run_security_scan:
            try:
                verdict, max_sev, findings_count, raw_report = self._run_skillspector(
                    src_path.resolve(), skillspector_path
                )
            except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
                if not allow_security_override and (activate or effective_require):
                    raise SecurityGateError(
                        f"Security scan failed for {resolved_skill_id}@{resolved_version}: {exc}"
                    ) from exc
                verdict, max_sev, findings_count = "ERROR", "NONE", 0
                raw_report = {"error": str(exc)}

            scan_summary = {
                "scanner": "skillspector",
                "verdict": verdict,
                "max_severity": max_sev,
                "findings_count": findings_count,
                "raw_report": raw_report,
                "reviewed": False,
            }
            if (
                activate
                and not allow_security_override
                and (max_sev == "CRITICAL" or verdict not in ("PASS", "WARN"))
            ):
                if dry_run:
                    return {
                        "action": "import",
                        "dry_run": True,
                        "would_block": True,
                        "skill_id": resolved_skill_id,
                        "version": resolved_version,
                        "content_hash": pkg.content_hash,
                        "snapshot_path": str(snapshot_dir),
                        "target_state": SkillState.STAGED.value,
                        "security_scan": scan_summary,
                    }

        target_state = SkillState.ACTIVE if activate else SkillState.STAGED
        plan = {
            "action": "import",
            "dry_run": dry_run,
            "skill_id": resolved_skill_id,
            "version": resolved_version,
            "content_hash": pkg.content_hash,
            "snapshot_path": str(snapshot_dir),
            "target_state": target_state.value,
            "activate": activate,
            "security_scan": scan_summary,
        }
        if dry_run:
            return plan

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT content_hash, snapshot_path FROM skill_versions WHERE skill_id = ? AND version = ?",
                (resolved_skill_id, resolved_version),
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] != pkg.content_hash:
                    raise ValueError(
                        f"Immutable version conflict: {resolved_skill_id}@{resolved_version} "
                        "already exists with a different content_hash"
                    )
                if scan_summary is not None:
                    self._insert_security_scan(
                        conn, resolved_skill_id, resolved_version, pkg.content_hash, scan_summary
                    )
                if activate:
                    self._activate_in_conn(
                        conn,
                        resolved_skill_id,
                        resolved_version,
                        allow_security_override=allow_security_override,
                        require_security_scan=(effective_require or run_security_scan),
                        reason="import with activate=True",
                        actor=actor,
                    )
                plan["reused_snapshot"] = True
                return plan

        created_snapshot = False
        if not snapshot_dir.exists():
            snapshot_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src_path.resolve(), snapshot_dir)
            created_snapshot = True

        try:
            with self._connect() as conn:
                now = utc_now_iso()
                provenance = dict(pkg.provenance)
                provenance["snapshot_path"] = str(snapshot_dir)
                provenance["source_uri"] = resolved_source_uri
                modules_payload = [
                    {
                        "relative_path": m.relative_path,
                        "heading": m.heading,
                        "byte_size": m.byte_size,
                        "content_hash": m.content_hash,
                        "text": m.text,
                    }
                    for m in pkg.modules
                ]
                conn.execute(
                    """
                    INSERT INTO skill_versions (
                        skill_id, version, content_hash, snapshot_path, source_uri,
                        license_id, name, description, body, triggers_json,
                        exclusions_json, aliases_json, dependencies_json, conflicts_json,
                        modules_json, scripts_json, assets_json, state, pinned,
                        provenance_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resolved_skill_id,
                        resolved_version,
                        pkg.content_hash,
                        str(snapshot_dir),
                        resolved_source_uri,
                        resolved_license,
                        pkg.name,
                        pkg.description,
                        pkg.body,
                        json.dumps(pkg.triggers, ensure_ascii=False),
                        json.dumps(pkg.exclusions, ensure_ascii=False),
                        json.dumps(pkg.aliases_ru_en, ensure_ascii=False),
                        json.dumps(pkg.dependencies, ensure_ascii=False),
                        json.dumps(pkg.conflicts_with, ensure_ascii=False),
                        json.dumps(modules_payload, ensure_ascii=False),
                        json.dumps(pkg.scripts, ensure_ascii=False),
                        json.dumps(pkg.assets, ensure_ascii=False),
                        SkillState.STAGED.value,
                        0,
                        json.dumps(provenance, ensure_ascii=False),
                        now,
                    ),
                )
                self._record_lifecycle(
                    conn,
                    skill_id=resolved_skill_id,
                    version=resolved_version,
                    from_state=None,
                    to_state=SkillState.STAGED,
                    action="import",
                    reason=f"Imported from {resolved_source_uri}",
                    actor=actor,
                )

                pkg_for_enrich = (
                    pkg
                    if pkg.skill_id == resolved_skill_id
                    else replace(pkg, skill_id=resolved_skill_id)
                )
                self._save_enriched_metadata_in_conn(
                    conn,
                    enrich_skill_deterministic(pkg_for_enrich),
                    version=resolved_version,
                )

                if scan_summary is not None:
                    self._insert_security_scan(
                        conn, resolved_skill_id, resolved_version, pkg.content_hash, scan_summary
                    )

                if activate:
                    self._activate_in_conn(
                        conn,
                        resolved_skill_id,
                        resolved_version,
                        allow_security_override=allow_security_override,
                        require_security_scan=(effective_require or run_security_scan),
                        reason="import with activate=True",
                        actor=actor,
                    )
        except Exception:
            if created_snapshot and snapshot_dir.exists():
                shutil.rmtree(snapshot_dir, ignore_errors=True)
            raise

        return plan

    def _insert_security_scan(
        self,
        conn: sqlite3.Connection,
        skill_id: str,
        version: str,
        content_hash: str,
        scan_summary: dict[str, Any],
    ) -> SecurityScanResult:
        scan = SecurityScanResult(
            scan_id=uuid.uuid4().hex,
            skill_id=skill_id,
            version=version,
            content_hash=content_hash,
            scanner=str(scan_summary["scanner"]),
            verdict=str(scan_summary["verdict"]),
            max_severity=str(scan_summary["max_severity"]),
            findings_count=int(scan_summary["findings_count"]),
            raw_report=dict(scan_summary.get("raw_report", {})),
            reviewed=bool(scan_summary.get("reviewed", False)),
        )
        conn.execute(
            """
            INSERT INTO security_scans (
                scan_id, skill_id, version, content_hash, scanner,
                verdict, max_severity, findings_count, raw_report_json,
                reviewed, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scan.scan_id,
                scan.skill_id,
                scan.version,
                scan.content_hash,
                scan.scanner,
                scan.verdict,
                scan.max_severity,
                scan.findings_count,
                json.dumps(scan.raw_report, ensure_ascii=False),
                1 if scan.reviewed else 0,
                scan.created_at,
            ),
        )
        return scan

    def record_security_scan(
        self,
        skill_id: str,
        version: str,
        scanner: str,
        verdict: str,
        max_severity: str,
        findings_count: int = 0,
        raw_report: dict[str, Any] | None = None,
        reviewed: bool = False,
    ) -> SecurityScanResult:
        """Record a security scan verdict for an existing skill version."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT content_hash FROM skill_versions WHERE skill_id = ? AND version = ?",
                (skill_id, version),
            ).fetchone()
            if row is None:
                raise SkillNotFoundError(f"Skill version not found: {skill_id}@{version}")
            return self._insert_security_scan(
                conn,
                skill_id=skill_id,
                version=version,
                content_hash=row["content_hash"],
                scan_summary={
                    "scanner": scanner,
                    "verdict": verdict.upper(),
                    "max_severity": max_severity.upper(),
                    "findings_count": findings_count,
                    "raw_report": raw_report or {},
                    "reviewed": reviewed,
                },
            )

    def _activate_in_conn(
        self,
        conn: sqlite3.Connection,
        skill_id: str,
        version: str,
        allow_security_override: bool = False,
        require_security_scan: bool | None = None,
        action: str = "activate",
        reason: str = "",
        actor: str = "system",
    ) -> None:
        target = conn.execute(
            "SELECT state, content_hash FROM skill_versions WHERE skill_id = ? AND version = ?",
            (skill_id, version),
        ).fetchone()
        if target is None:
            raise SkillNotFoundError(f"Skill version not found: {skill_id}@{version}")

        self._check_security_gate(
            conn,
            skill_id,
            version,
            allow_security_override,
            content_hash=str(target["content_hash"]),
            require_security_scan=require_security_scan,
        )

        active_row = conn.execute(
            "SELECT active_version FROM active_versions WHERE skill_id = ?",
            (skill_id,),
        ).fetchone()
        prev_version = active_row["active_version"] if active_row else None

        if prev_version and prev_version != version:
            prev_row = conn.execute(
                "SELECT state FROM skill_versions WHERE skill_id = ? AND version = ?",
                (skill_id, prev_version),
            ).fetchone()
            prev_state = SkillState(prev_row["state"]) if prev_row else SkillState.ACTIVE
            conn.execute(
                "UPDATE skill_versions SET state = ? WHERE skill_id = ? AND version = ?",
                (SkillState.STAGED.value, skill_id, prev_version),
            )
            self._record_lifecycle(
                conn,
                skill_id=skill_id,
                version=prev_version,
                from_state=prev_state,
                to_state=SkillState.STAGED,
                action=f"{action}_supersede",
                reason=f"Superseded by {version}",
                actor=actor,
            )

        from_state = SkillState(target["state"])
        conn.execute(
            "UPDATE skill_versions SET state = ? WHERE skill_id = ? AND version = ?",
            (SkillState.ACTIVE.value, skill_id, version),
        )
        now = utc_now_iso()
        if active_row is None:
            conn.execute(
                """
                INSERT INTO active_versions (skill_id, active_version, previous_version, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (skill_id, version, prev_version, now),
            )
        else:
            conn.execute(
                """
                UPDATE active_versions
                SET active_version = ?, previous_version = ?, updated_at = ?
                WHERE skill_id = ?
                """,
                (
                    version,
                    prev_version if prev_version != version else active_row["previous_version"],
                    now,
                    skill_id,
                ),
            )

        self._record_lifecycle(
            conn,
            skill_id=skill_id,
            version=version,
            from_state=from_state,
            to_state=SkillState.ACTIVE,
            action=action,
            reason=reason,
            actor=actor,
        )

    def activate_version(
        self,
        skill_id: str,
        version: str,
        allow_security_override: bool = False,
        require_security_scan: bool | None = None,
        reason: str = "",
        actor: str = "system",
    ) -> SkillPackage:
        """Atomically activate a staged/existing version of a skill."""
        with self._connect() as conn:
            self._activate_in_conn(
                conn,
                skill_id=skill_id,
                version=version,
                allow_security_override=allow_security_override,
                require_security_scan=require_security_scan,
                action="activate",
                reason=reason,
                actor=actor,
            )
        return self.get_skill(skill_id, version=version)

    def rollback(
        self,
        skill_id: str,
        to_version: str | None = None,
        reason: str = "",
        actor: str = "system",
    ) -> SkillPackage:
        """Atomically roll back active pointer to previous (or target) version."""
        with self._connect() as conn:
            active_row = conn.execute(
                "SELECT active_version, previous_version FROM active_versions WHERE skill_id = ?",
                (skill_id,),
            ).fetchone()
            if active_row is None:
                raise SkillNotFoundError(f"No active version recorded for skill: {skill_id}")

            target_version = to_version or active_row["previous_version"]
            if not target_version:
                raise SkillNotFoundError(
                    f"No previous version available to roll back skill: {skill_id}"
                )
            if target_version == active_row["active_version"]:
                raise ValueError(
                    f"Skill {skill_id} is already at version {target_version}"
                )

            prev_active_row = conn.execute(
                "SELECT content_hash FROM skill_versions WHERE skill_id = ? AND version = ?",
                (skill_id, active_row["active_version"]),
            ).fetchone()
            if prev_active_row is not None:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO rolled_back_hashes (
                        skill_id, content_hash, rolled_back_version, rolled_back_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        skill_id,
                        str(prev_active_row["content_hash"]),
                        str(active_row["active_version"]),
                        utc_now_iso(),
                    ),
                )

            self._activate_in_conn(
                conn,
                skill_id=skill_id,
                version=target_version,
                allow_security_override=False,
                action="rollback",
                reason=reason or f"Rollback from {active_row['active_version']} to {target_version}",
                actor=actor,
            )
        return self.get_skill(skill_id, version=target_version, active_only=False)

    def is_rolled_back_hash(self, skill_id: str, content_hash: str) -> bool:
        """Return True if (skill_id, content_hash) was explicitly rolled back."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM rolled_back_hashes WHERE skill_id = ? AND content_hash = ?",
                (skill_id, content_hash),
            ).fetchone()
        return row is not None

    def set_pin(
        self,
        skill_id: str,
        pinned: bool,
        reason: str = "",
        actor: str = "system",
    ) -> SkillPackage:
        """Pin or unpin a skill (pinned skills cannot be archived or deactivated)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT version, state FROM skill_versions WHERE skill_id = ?",
                (skill_id,),
            ).fetchall()
            if not rows:
                raise SkillNotFoundError(f"Skill not found: {skill_id}")

            conn.execute(
                "UPDATE skill_versions SET pinned = ? WHERE skill_id = ?",
                (1 if pinned else 0, skill_id),
            )
            pkg = self.get_skill(skill_id, active_only=False)
            self._record_lifecycle(
                conn,
                skill_id=skill_id,
                version=pkg.version,
                from_state=pkg.state,
                to_state=pkg.state,
                action="pin" if pinned else "unpin",
                reason=reason,
                actor=actor,
            )
        return self.get_skill(skill_id, active_only=False)

    def set_lifecycle_state(
        self,
        skill_id: str,
        state: SkillState | str,
        dry_run: bool = False,
        reason: str = "",
        actor: str = "system",
    ) -> dict[str, Any]:
        """Transition the current/active version of a skill to a new lifecycle state."""
        target_state = SkillState(state)
        pkg = self.get_skill(skill_id, active_only=False)

        if pkg.pinned and target_state in (SkillState.ARCHIVED, SkillState.STAGED):
            raise PinnedSkillError(
                f"Skill {skill_id!r} is pinned and cannot be transitioned to {target_state.value}"
            )

        plan = {
            "action": "set_lifecycle_state",
            "dry_run": dry_run,
            "skill_id": skill_id,
            "version": pkg.version,
            "from_state": pkg.state.value,
            "to_state": target_state.value,
        }
        if dry_run:
            return plan

        with self._connect() as conn:
            conn.execute(
                "UPDATE skill_versions SET state = ? WHERE skill_id = ? AND version = ?",
                (target_state.value, skill_id, pkg.version),
            )
            if target_state in (SkillState.ARCHIVED, SkillState.STAGED):
                conn.execute(
                    "DELETE FROM active_versions WHERE skill_id = ? AND active_version = ?",
                    (skill_id, pkg.version),
                )
            self._record_lifecycle(
                conn,
                skill_id=skill_id,
                version=pkg.version,
                from_state=pkg.state,
                to_state=target_state,
                action="lifecycle_transition",
                reason=reason,
                actor=actor,
            )
        return plan

    def add_overlay(
        self,
        skill_id: str,
        scope: Scope | str = Scope.PROJECT,
        extra_aliases: Sequence[str] | None = None,
        extra_exclusions: Sequence[str] | None = None,
        extra_instructions: str = "",
        disabled: bool = False,
        overlay_id: str | None = None,
        scope_target: str | None = None,
    ) -> SkillOverlay:
        """Attach a non-destructive overlay to a skill without modifying immutable files."""
        scope_val = Scope(scope).value if isinstance(scope, Scope) else Scope(str(scope)).value
        norm_target = str(scope_target).strip() if scope_target is not None else None
        if norm_target == "":
            norm_target = None
        overlay = SkillOverlay(
            overlay_id=overlay_id or uuid.uuid4().hex,
            skill_id=skill_id,
            scope=scope_val,
            scope_target=norm_target,
            extra_aliases=list(extra_aliases or []),
            extra_exclusions=list(extra_exclusions or []),
            extra_instructions=extra_instructions,
            disabled=disabled,
        )
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM skill_versions WHERE skill_id = ? LIMIT 1",
                (skill_id,),
            ).fetchone()
            if exists is None:
                raise SkillNotFoundError(f"Cannot add overlay; skill not found: {skill_id}")

            conn.execute(
                """
                INSERT INTO overlays (
                    overlay_id, skill_id, scope, scope_target, extra_aliases_json,
                    extra_exclusions_json, extra_instructions, disabled, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    overlay.overlay_id,
                    overlay.skill_id,
                    scope_val,
                    norm_target,
                    json.dumps(overlay.extra_aliases, ensure_ascii=False),
                    json.dumps(overlay.extra_exclusions, ensure_ascii=False),
                    overlay.extra_instructions,
                    1 if overlay.disabled else 0,
                    overlay.created_at,
                ),
            )
        return overlay

    def remove_overlay(self, overlay_id: str) -> bool:
        """Remove an overlay by ID. Returns True if a row was deleted."""
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM overlays WHERE overlay_id = ?", (overlay_id,))
            return cursor.rowcount > 0

    def get_overlays(self, skill_id: str) -> list[SkillOverlay]:
        """List all overlays registered for a skill."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM overlays WHERE skill_id = ? ORDER BY created_at ASC",
                (skill_id,),
            ).fetchall()
        return [
            SkillOverlay(
                overlay_id=r["overlay_id"],
                skill_id=r["skill_id"],
                scope=Scope(r["scope"]),
                scope_target=r["scope_target"] if "scope_target" in r.keys() else None,
                extra_aliases=json.loads(r["extra_aliases_json"]),
                extra_exclusions=json.loads(r["extra_exclusions_json"]),
                extra_instructions=r["extra_instructions"],
                disabled=bool(r["disabled"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def get_effective_skill(
        self,
        skill_id: str,
        scope_chain: Sequence[Scope | str] = (Scope.GLOBAL, Scope.PROJECT, Scope.AGENT),
        version: str | None = None,
        active_only: bool = True,
        project_id: str | None = None,
        profile_id: str | None = None,
    ) -> SkillPackage:
        """Return a SkillPackage with matching overlays applied non-destructively at read time."""
        pkg = self.get_skill(skill_id, version=version, active_only=active_only)
        overlays = self.get_overlays(skill_id)
        normalized_chain = [
            s.value if isinstance(s, Scope) else Scope(str(s)).value for s in scope_chain
        ]
        by_scope: dict[str, list[SkillOverlay]] = {s: [] for s in normalized_chain}
        for ov in overlays:
            ov_scope = ov.scope.value if isinstance(ov.scope, Scope) else str(ov.scope)
            if ov_scope not in by_scope:
                continue
            if ov_scope == Scope.PROJECT.value and ov.scope_target is not None:
                if project_id != ov.scope_target:
                    continue
            elif ov_scope == Scope.AGENT.value and ov.scope_target is not None:
                if profile_id != ov.scope_target:
                    continue
            by_scope[ov_scope].append(ov)

        merged_aliases = list(pkg.aliases_ru_en)
        merged_exclusions = list(pkg.exclusions)
        extra_instruction_blocks: list[str] = []
        disabled = False
        applied_ids: list[str] = []

        for scope_name in normalized_chain:
            for ov in by_scope[scope_name]:
                applied_ids.append(ov.overlay_id)
                for alias in ov.extra_aliases:
                    if alias not in merged_aliases:
                        merged_aliases.append(alias)
                for excl in ov.extra_exclusions:
                    if excl not in merged_exclusions:
                        merged_exclusions.append(excl)
                if ov.extra_instructions.strip():
                    extra_instruction_blocks.append(
                        f"[{scope_name} overlay]\n{ov.extra_instructions.strip()}"
                    )
                if ov.disabled:
                    disabled = True

        effective_body = pkg.body
        if extra_instruction_blocks:
            effective_body = f"{pkg.body}\n\n" + "\n\n".join(extra_instruction_blocks)

        provenance = dict(pkg.provenance)
        provenance["applied_overlays"] = applied_ids
        provenance["overlay_disabled"] = disabled

        return SkillPackage(
            skill_id=pkg.skill_id,
            version=pkg.version,
            content_hash=pkg.content_hash,
            source_uri=pkg.source_uri,
            license_id=pkg.license_id,
            name=pkg.name,
            description=pkg.description,
            body=effective_body,
            triggers=list(pkg.triggers),
            exclusions=merged_exclusions,
            aliases_ru_en=merged_aliases,
            dependencies=list(pkg.dependencies),
            conflicts_with=list(pkg.conflicts_with),
            modules=list(pkg.modules),
            scripts=list(pkg.scripts),
            assets=list(pkg.assets),
            state=pkg.state,
            pinned=pkg.pinned,
            provenance=provenance,
        )

    def update_source_uri(
        self,
        skill_id: str,
        version: str,
        new_source_uri: str,
    ) -> bool:
        """Update source_uri in place for an existing skill version (e.g. cross-root move)."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE skill_versions
                SET source_uri = ?
                WHERE skill_id = ? AND version = ?
                """,
                (new_source_uri, skill_id, version),
            )
            return cursor.rowcount > 0

    def get_skill(
        self,
        skill_id: str,
        version: str | None = None,
        active_only: bool = True,
    ) -> SkillPackage:
        """Fetch a specific version or the active version of a skill.

        When active_only=True (default), only ACTIVE skills are returned and
        fallback to STAGED/ARCHIVED/STALE versions is disallowed.
        """
        with self._connect() as conn:
            if version is not None:
                if active_only:
                    row = conn.execute(
                        "SELECT * FROM skill_versions WHERE skill_id = ? AND version = ? AND state = ?",
                        (skill_id, version, SkillState.ACTIVE.value),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM skill_versions WHERE skill_id = ? AND version = ?",
                        (skill_id, version),
                    ).fetchone()
            else:
                if active_only:
                    row = conn.execute(
                        """
                        SELECT sv.*
                        FROM active_versions av
                        JOIN skill_versions sv
                          ON sv.skill_id = av.skill_id AND sv.version = av.active_version
                        WHERE av.skill_id = ? AND sv.state = ?
                        """,
                        (skill_id, SkillState.ACTIVE.value),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT sv.*
                        FROM active_versions av
                        JOIN skill_versions sv
                          ON sv.skill_id = av.skill_id AND sv.version = av.active_version
                        WHERE av.skill_id = ?
                        """,
                        (skill_id,),
                    ).fetchone()
                    if row is None:
                        row = conn.execute(
                            """
                            SELECT * FROM skill_versions
                            WHERE skill_id = ?
                            ORDER BY created_at DESC
                            LIMIT 1
                            """,
                            (skill_id,),
                        ).fetchone()
        if row is None:
            msg = f"Skill not found: {skill_id}" + (f"@{version}" if version else "")
            raise SkillNotFoundError(msg)
        return self._row_to_skill_package(row)

    def _resolve_enriched_version_in_conn(
        self, conn: sqlite3.Connection, skill_id: str
    ) -> str | None:
        row = conn.execute(
            "SELECT active_version FROM active_versions WHERE skill_id = ?",
            (skill_id,),
        ).fetchone()
        if row is not None:
            return str(row["active_version"])
        row = conn.execute(
            """
            SELECT version FROM skill_versions
            WHERE skill_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (skill_id,),
        ).fetchone()
        if row is not None:
            return str(row["version"])
        return None

    def _save_enriched_metadata_in_conn(
        self,
        conn: sqlite3.Connection,
        enriched: EnrichedMetadata,
        version: str,
    ) -> None:
        conn.execute(
            """
            INSERT OR REPLACE INTO enriched_metadata (
                skill_id, version, content_hash, enriched_json, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                enriched.skill_id,
                version,
                enriched.source_skill_hash,
                json.dumps(enriched.to_dict(), ensure_ascii=False),
                utc_now_iso(),
            ),
        )

    def save_enriched_metadata(
        self, enriched: EnrichedMetadata, version: str | None = None
    ) -> None:
        """Persist deterministic EnrichedMetadata for a skill version."""
        with self._connect() as conn:
            resolved_version = version or self._resolve_enriched_version_in_conn(
                conn, enriched.skill_id
            )
            if resolved_version is None:
                resolved_version = "0.0.0"
            self._save_enriched_metadata_in_conn(conn, enriched, resolved_version)

    def get_enriched_metadata(
        self, skill_id: str, version: str | None = None
    ) -> dict[str, Any] | None:
        """Return persisted enriched metadata dict for a skill version (active/latest if version is None)."""
        with self._connect() as conn:
            if version is not None:
                row = conn.execute(
                    """
                    SELECT enriched_json FROM enriched_metadata
                    WHERE skill_id = ? AND version = ?
                    """,
                    (skill_id, version),
                ).fetchone()
            else:
                resolved_version = self._resolve_enriched_version_in_conn(conn, skill_id)
                row = None
                if resolved_version is not None:
                    row = conn.execute(
                        """
                        SELECT enriched_json FROM enriched_metadata
                        WHERE skill_id = ? AND version = ?
                        """,
                        (skill_id, resolved_version),
                    ).fetchone()
                if row is None:
                    row = conn.execute(
                        """
                        SELECT enriched_json FROM enriched_metadata
                        WHERE skill_id = ?
                        ORDER BY updated_at DESC
                        LIMIT 1
                        """,
                        (skill_id,),
                    ).fetchone()
        if row is None:
            return None
        return json.loads(row["enriched_json"])

    def list_skills(self, include_archived: bool = False) -> list[SkillPackage]:
        """List skills (active version if present, otherwise latest version per skill_id)."""
        with self._connect() as conn:
            skill_ids = [
                r["skill_id"]
                for r in conn.execute(
                    "SELECT DISTINCT skill_id FROM skill_versions ORDER BY skill_id ASC"
                ).fetchall()
            ]
        results: list[SkillPackage] = []
        for sid in skill_ids:
            pkg = self.get_skill(sid, active_only=False)
            if not include_archived and pkg.state == SkillState.ARCHIVED:
                continue
            results.append(pkg)
        return results

    def get_history(self, skill_id: str) -> list[LifecycleEvent]:
        """Return chronological lifecycle events for a skill."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM lifecycle_log WHERE skill_id = ? ORDER BY created_at ASC, rowid ASC",
                (skill_id,),
            ).fetchall()
        return [
            LifecycleEvent(
                event_id=r["event_id"],
                skill_id=r["skill_id"],
                version=r["version"],
                from_state=SkillState(r["from_state"]) if r["from_state"] else None,
                to_state=SkillState(r["to_state"]),
                action=r["action"],
                reason=r["reason"],
                actor=r["actor"],
                created_at=r["created_at"],
                metadata=json.loads(r["metadata_json"]),
            )
            for r in rows
        ]
