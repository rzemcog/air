"""Unified CLI entrypoint for air-runtime."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .core import AIRCore
from .hermes_bridge import HermesProposalBridge
from .mcp_server import AIRMcpServer
from .models import SkillState, TraceStage


def _print_output(payload: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    elif isinstance(payload, str):
        print(payload)
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        dest="json_sub",
        action="store_true",
        help="Emit machine-readable JSON output",
    )

    parser = argparse.ArgumentParser(prog="air-runtime", description="AIR Skills Runtime CLI")
    parser.add_argument(
        "--root",
        default=".air-registry",
        help="Registry/workspace root directory (default: .air-registry)",
    )
    parser.add_argument(
        "--source-dir",
        action="append",
        default=None,
        help="Optional source skills directory for lazy auto-sync and sync-dir (repeatable)",
    )
    parser.add_argument(
        "--ollama-url",
        default="http://127.0.0.1:11434",
        help="Ollama base URL (default: http://127.0.0.1:11434)",
    )
    parser.add_argument(
        "--ollama-model",
        default="bge-m3:latest",
        help="Ollama embedding model (default: bge-m3:latest)",
    )
    parser.add_argument(
        "--no-embeddings",
        action="store_true",
        help="Disable dense embeddings and run in FTS5-only mode",
    )
    parser.add_argument(
        "--require-security-scan",
        action="store_true",
        help="Enforce fail-closed security scan gate on activation and auto-sync",
    )
    parser.add_argument(
        "--json",
        dest="json_root",
        action="store_true",
        help="Emit machine-readable JSON output",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # --- M2 Registry lifecycle commands ---
    imp = sub.add_parser("import", parents=[common], help="Import a skill directory into the registry")
    imp.add_argument("source_dir", help="Path to skill directory containing SKILL.md")
    imp.add_argument("--skill-id", default=None)
    imp.add_argument("--version", default=None)
    imp.add_argument("--source-uri", default="")
    imp.add_argument("--license-id", default="")
    imp.add_argument("--scan", action="store_true", help="Run SkillSpector static scan")
    imp.add_argument("--activate", action="store_true", help="Activate immediately after import")
    imp.add_argument("--dry-run", action="store_true", help="Preview import without writing")

    act = sub.add_parser("activate", parents=[common], help="Activate a specific skill version")
    act.add_argument("skill_id")
    act.add_argument("version")
    act.add_argument("--allow-security-override", action="store_true")

    rb = sub.add_parser("rollback", parents=[common], help="Roll back a skill to previous or target version")
    rb.add_argument("skill_id")
    rb.add_argument("--to-version", default=None)

    ls = sub.add_parser("list", parents=[common], help="List skills in the registry")
    ls.add_argument("--include-archived", action="store_true")

    hist = sub.add_parser("history", parents=[common], help="Show lifecycle history for a skill")
    hist.add_argument("skill_id")

    pin = sub.add_parser("pin", parents=[common], help="Pin or unpin a skill")
    pin.add_argument("skill_id")
    pin.add_argument("--unpin", action="store_true")

    st = sub.add_parser("state", parents=[common], help="Transition skill lifecycle state")
    st.add_argument("skill_id")
    st.add_argument("target_state", choices=[s.value for s in SkillState])
    st.add_argument("--dry-run", action="store_true")

    # --- M4 Core, Session, Trace, MCP commands ---
    sync_p = sub.add_parser("sync", parents=[common], help="Synchronize search index from registry")
    sync_p.add_argument("--no-embeddings", dest="sync_no_embeddings", action="store_true")
    sync_p.add_argument(
        "--embed-modules",
        dest="sync_embed_modules",
        action="store_true",
        default=None,
        help="Also embed module sections and references",
    )

    sync_dir_p = sub.add_parser(
        "sync-dir",
        parents=[common],
        help="Synchronize skills from a source directory into registry and index",
    )
    sync_dir_p.add_argument("target_source_dir", metavar="source_dir", nargs="?", default=None, help="Source skills directory")
    sync_dir_p.add_argument("--skill-id", default=None, help="Sync only a specific skill_id")
    sync_dir_p.add_argument(
        "--trust-new",
        action="store_true",
        help="Activate newly discovered skills instead of staging them",
    )
    sync_dir_p.add_argument("--force", action="store_true", help="Bypass throttle and mtime cache")
    sync_dir_p.add_argument("--dry-run", action="store_true", help="Preview changes without writing")
    sync_dir_p.add_argument("--no-embeddings", dest="sync_dir_no_embeddings", action="store_true")
    sync_dir_p.add_argument(
        "--embed-modules",
        dest="sync_dir_embed_modules",
        action="store_true",
        default=None,
        help="Also embed module sections and references",
    )

    route_p = sub.add_parser("route", parents=[common], help="Route a query, gate selection, and selectively load")
    route_p.add_argument("query", help="User query")
    route_p.add_argument("--session-id", default="default")
    route_p.add_argument("--max-ref-modules", type=int, default=2)
    route_p.add_argument("--no-fts-fallback", action="store_true")
    route_p.add_argument("--dry-run", action="store_true")
    route_p.add_argument("--no-bodies", action="store_true", help="Omit skill bodies from output")
    route_mod_grp = route_p.add_mutually_exclusive_group()
    route_mod_grp.add_argument(
        "--module-retrieval",
        dest="route_module_retrieval",
        action="store_true",
        default=None,
        help="Force enable 2-level module retrieval",
    )
    route_mod_grp.add_argument(
        "--no-module-retrieval",
        dest="route_module_retrieval",
        action="store_false",
        help="Force disable 2-level module retrieval (Arm A)",
    )

    load_p = sub.add_parser("load", parents=[common], help="Revision-pinned selective load for a skill")
    load_p.add_argument("skill_id")
    load_p.add_argument("--version", default=None)
    load_p.add_argument("--query", default="")
    load_p.add_argument("--session-id", default="default")
    load_p.add_argument("--max-ref-modules", type=int, default=2)
    load_p.add_argument("--dry-run", action="store_true")

    rec_p = sub.add_parser("recover", parents=[common], help="Record compaction and produce recovery plan")
    rec_p.add_argument("--session-id", default="default")

    sub.add_parser("status", parents=[common], help="Show registry, index, and Ollama health status")

    trace_p = sub.add_parser("trace", parents=[common], help="Inspect privacy-safe JSONL trace events")
    trace_p.add_argument("--session-id", default=None)
    trace_p.add_argument("--stage", choices=[s.value for s in TraceStage], default=None)
    trace_p.add_argument("--limit", type=int, default=50)

    eval_p = sub.add_parser("eval-policy", parents=[common], help="Evaluate Schema v1 policies against facts JSON")
    eval_p.add_argument("--facts-json", required=True, help="JSON object of typed facts")
    eval_p.add_argument("--host-denied", action="store_true", help="Set host_authorized=False")

    h_scan = sub.add_parser(
        "hermes-scan",
        parents=[common],
        help="Read-only scan of a Hermes home/skills directory for staging proposals",
    )
    h_scan.add_argument("--hermes-home", default=None, help="Path to Hermes home or skills directory")

    h_stage = sub.add_parser(
        "hermes-stage",
        parents=[common],
        help="Stage Hermes skill proposals into AIR STAGED lifecycle (never ACTIVE)",
    )
    h_stage.add_argument("--hermes-home", default=None, help="Path to Hermes home or skills directory")
    h_stage.add_argument("--skill-id", default=None, help="Stage only the proposal matching skill_id")
    h_stage.add_argument("--dry-run", action="store_true", help="Preview staging without writing")

    sub.add_parser("mcp-serve", parents=[common], help="Run stdio JSON-RPC 2.0 MCP server")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json_root", False) or getattr(args, "json_sub", False))

    use_embeddings = not bool(args.no_embeddings)
    source_dirs = [Path(p) for p in args.source_dir] if args.source_dir else None
    core = AIRCore(
        workspace_dir=Path(args.root),
        ollama_url=args.ollama_url,
        ollama_model=args.ollama_model,
        use_embeddings=use_embeddings,
        source_skills_dirs=source_dirs,
        require_security_scan=bool(args.require_security_scan),
    )
    registry = core.registry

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
        _print_output(result, as_json=True)
        return 0

    if args.command == "activate":
        pkg = registry.activate_version(
            args.skill_id,
            args.version,
            allow_security_override=args.allow_security_override,
        )
        _print_output({"skill_id": pkg.skill_id, "version": pkg.version, "state": pkg.state.value}, as_json=True)
        return 0

    if args.command == "rollback":
        pkg = registry.rollback(args.skill_id, to_version=args.to_version)
        _print_output({"skill_id": pkg.skill_id, "version": pkg.version, "state": pkg.state.value}, as_json=True)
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
        _print_output(payload, as_json=True)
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
        _print_output(payload, as_json=True)
        return 0

    if args.command == "pin":
        pkg = registry.set_pin(args.skill_id, pinned=not args.unpin)
        _print_output({"skill_id": pkg.skill_id, "pinned": pkg.pinned}, as_json=True)
        return 0

    if args.command == "state":
        res = registry.set_lifecycle_state(
            args.skill_id,
            SkillState(args.target_state),
            dry_run=args.dry_run,
        )
        _print_output(res, as_json=True)
        return 0

    if args.command == "sync":
        embed_flag = use_embeddings and not bool(getattr(args, "sync_no_embeddings", False))
        report = core.sync(
            use_embeddings=embed_flag,
            embed_modules=getattr(args, "sync_embed_modules", None),
        )
        payload = {
            "indexed": report.indexed,
            "updated": report.updated,
            "removed": report.removed,
            "reembedded": report.reembedded,
            "embedding_status": report.embedding_status,
            "embedding_model": report.embedding_model,
            "index_revision": report.index_revision,
            "error_detail": report.error_detail,
        }
        _print_output(payload, as_json=as_json)
        return 0

    if args.command == "sync-dir":
        embed_flag = use_embeddings and not bool(getattr(args, "sync_dir_no_embeddings", False))
        summary = core.sync_from_source_dir(
            source_dir=Path(args.target_source_dir) if args.target_source_dir else None,
            skill_id=args.skill_id,
            trust_new=bool(args.trust_new),
            force=bool(args.force),
            dry_run=bool(args.dry_run),
            use_embeddings=embed_flag,
            embed_modules=getattr(args, "sync_dir_embed_modules", None),
        )
        _print_output(summary.to_dict(), as_json=as_json)
        return 0

    if args.command == "route":
        turn = core.route_and_load(
            query=args.query,
            session_id=args.session_id,
            allow_fts_fallback=not bool(args.no_fts_fallback),
            max_ref_modules=args.max_ref_modules,
            dry_run=args.dry_run,
            enable_module_retrieval=getattr(args, "route_module_retrieval", None),
        )
        payload = turn.to_dict(include_bodies=not bool(args.no_bodies))
        _print_output(payload, as_json=as_json)
        return 0

    if args.command == "load":
        load_res, state, trace_ids = core.load_skill(
            skill_id=args.skill_id,
            version=args.version,
            query=args.query,
            session_id=args.session_id,
            max_ref_modules=args.max_ref_modules,
            dry_run=args.dry_run,
        )
        payload = {
            "session_id": state.session_id,
            "generation": state.generation,
            "skills": [
                {
                    "skill_id": sk.skill_id,
                    "version": sk.version,
                    "content_hash": sk.content_hash,
                    "body": sk.body,
                    "loaded_modules": [
                        {
                            "relative_path": m.relative_path,
                            "heading": m.heading,
                            "content_hash": m.content_hash,
                            "text": m.text,
                        }
                        for m in sk.loaded_modules
                    ],
                    "saved_chars": sk.saved_chars,
                    "reduction_pct": round(sk.reduction_pct, 2),
                }
                for sk in load_res.skills
            ],
            "trace_ids": trace_ids,
        }
        _print_output(payload, as_json=as_json)
        return 0

    if args.command == "recover":
        plan = core.recover_session(args.session_id)
        _print_output(plan.to_dict(), as_json=as_json)
        return 0

    if args.command == "status":
        _print_output(core.status(), as_json=as_json)
        return 0

    if args.command == "trace":
        events = core.trace_logger.read_events(
            session_id=args.session_id,
            stage=args.stage,
            limit=args.limit,
        )
        _print_output(events, as_json=as_json)
        return 0

    if args.command == "eval-policy":
        facts = json.loads(args.facts_json)
        if not isinstance(facts, dict):
            raise ValueError("--facts-json must decode to a JSON object")
        result = core.evaluate_policies(
            facts,
            host_authorized=not bool(args.host_denied),
        )
        _print_output(result.to_dict(), as_json=as_json)
        return 0

    if args.command in ("hermes-scan", "hermes-stage"):
        hermes_home = (
            Path(args.hermes_home)
            if args.hermes_home
            else Path.home() / "AppData" / "Local" / "hermes"
        )
        skills_dir = (
            hermes_home / "skills"
            if (hermes_home / "skills").is_dir()
            else hermes_home
        )
        profile_name = hermes_home.name or "default"
        bridge = HermesProposalBridge()
        proposals = bridge.scan_hermes_profile(skills_dir, profile_name)

        if args.command == "hermes-scan":
            payload = {
                "hermes_home": str(hermes_home),
                "skills_dir": str(skills_dir),
                "count": len(proposals),
                "proposals": [p.to_dict() for p in proposals],
            }
            _print_output(payload, as_json=as_json)
            return 0

        if args.skill_id:
            proposals = [p for p in proposals if p.skill_id == args.skill_id]
            if not proposals:
                _print_output(
                    {
                        "hermes_home": str(hermes_home),
                        "skills_dir": str(skills_dir),
                        "error": f"No Hermes proposal found for skill_id={args.skill_id!r}",
                        "staged_count": 0,
                        "results": [],
                    },
                    as_json=as_json,
                )
                return 1

        results = [
            bridge.stage_proposal_into_air(
                prop,
                registry,
                dry_run=bool(args.dry_run),
            )
            for prop in proposals
        ]
        payload = {
            "hermes_home": str(hermes_home),
            "skills_dir": str(skills_dir),
            "dry_run": bool(args.dry_run),
            "staged_count": len(results),
            "results": results,
        }
        _print_output(payload, as_json=as_json)
        return 0

    if args.command == "mcp-serve":
        server = AIRMcpServer(core)
        return server.serve_stdio()

    return 1


if __name__ == "__main__":
    sys.exit(main())
