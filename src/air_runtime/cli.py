"""CLI entrypoint for air-runtime."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .models import SkillState
from .registry import SkillsRegistry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="air-runtime", description="AIR Skills Registry CLI")
    parser.add_argument(
        "--root",
        default=".air-registry",
        help="Registry root directory (default: .air-registry)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    imp = sub.add_parser("import", help="Import a skill directory into the registry")
    imp.add_argument("source_dir", help="Path to skill directory containing SKILL.md")
    imp.add_argument("--skill-id", default=None)
    imp.add_argument("--version", default=None)
    imp.add_argument("--source-uri", default="")
    imp.add_argument("--license-id", default="")
    imp.add_argument("--scan", action="store_true", help="Run SkillSpector static scan")
    imp.add_argument("--activate", action="store_true", help="Activate immediately after import")
    imp.add_argument("--dry-run", action="store_true", help="Preview import without writing")

    act = sub.add_parser("activate", help="Activate a specific skill version")
    act.add_argument("skill_id")
    act.add_argument("version")
    act.add_argument("--allow-security-override", action="store_true")

    rb = sub.add_parser("rollback", help="Roll back a skill to previous or target version")
    rb.add_argument("skill_id")
    rb.add_argument("--to-version", default=None)

    ls = sub.add_parser("list", help="List skills in the registry")
    ls.add_argument("--include-archived", action="store_true")

    hist = sub.add_parser("history", help="Show lifecycle history for a skill")
    hist.add_argument("skill_id")

    pin = sub.add_parser("pin", help="Pin or unpin a skill")
    pin.add_argument("skill_id")
    pin.add_argument("--unpin", action="store_true")

    st = sub.add_parser("state", help="Transition skill lifecycle state")
    st.add_argument("skill_id")
    st.add_argument("target_state", choices=[s.value for s in SkillState])
    st.add_argument("--dry-run", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    registry = SkillsRegistry(Path(args.root))

    if args.command == "import":
        result = registry.import_skill(
            source_dir=Path(args.source_dir),
            skill_id=args.skill_id,
            version=args.version,
            source_uri=args.source_uri,
            license_id=args.license_id,
            run_security_scan=args.scan,
            dry_run=args.dry_run,
            activate=args.activate,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if args.command == "activate":
        pkg = registry.activate_version(
            args.skill_id,
            args.version,
            allow_security_override=args.allow_security_override,
        )
        print(json.dumps({"skill_id": pkg.skill_id, "version": pkg.version, "state": pkg.state.value}))
        return 0

    if args.command == "rollback":
        pkg = registry.rollback(args.skill_id, to_version=args.to_version)
        print(json.dumps({"skill_id": pkg.skill_id, "version": pkg.version, "state": pkg.state.value}))
        return 0

    if args.command == "list":
        skills = registry.list_skills(include_archived=args.include_archived)
        payload = [
            {
                "skill_id": s.skill_id,
                "version": s.version,
                "state": s.state.value,
                "pinned": s.pinned,
                "content_hash": s.content_hash[:12],
            }
            for s in skills
        ]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if args.command == "history":
        events = registry.get_history(args.skill_id)
        payload = [
            {
                "event_id": e.event_id,
                "version": e.version,
                "from_state": e.from_state.value if e.from_state else None,
                "to_state": e.to_state.value,
                "action": e.action,
                "created_at": e.created_at,
            }
            for e in events
        ]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if args.command == "pin":
        pkg = registry.set_pin(args.skill_id, pinned=not args.unpin)
        print(json.dumps({"skill_id": pkg.skill_id, "pinned": pkg.pinned}))
        return 0

    if args.command == "state":
        res = registry.set_lifecycle_state(
            args.skill_id,
            SkillState(args.target_state),
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
