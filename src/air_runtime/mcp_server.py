"""Thin zero-dependency JSON-RPC 2.0 stdio MCP server for AIR Runtime."""

from __future__ import annotations

import io
import json
import sys
from typing import Any, BinaryIO, TextIO

from .core import AIRCore
from .models import AgentProfile
from .registry import SkillNotFoundError
from .session import validate_session_id

_SERVER_PROTOCOL_VERSION = "2024-11-05"

_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "air_search_skills",
        "description": (
            "Search registered Agent Skills and evaluate SelectionGate. "
            "Returns compact candidate cards and SelectionGate verdict without dumping full bodies."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "User query or task description"},
                "profile_tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional agent domain tags for profile-aware ranking",
                },
                "strict_profile": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true with profile_tags, reject candidates whose domain tags have no overlap with profile_tags",
                },
                "top_k": {
                    "type": "integer",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 50,
                },
                "allow_fts_fallback": {"type": "boolean", "default": True},
                "enable_module_retrieval": {
                    "type": "boolean",
                    "description": "Optional override for 2-level module retrieval (auto-enabled when module vectors exist)",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "air_load_skill",
        "description": (
            "Revision-pinned selective load returning SKILL.md body + matched references/ modules "
            "and emitting exposed/loaded trace events."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill_id": {"type": "string", "description": "Target skill identifier"},
                "version": {
                    "type": "string",
                    "description": "Optional pinned version (defaults to active version)",
                },
                "query": {
                    "type": "string",
                    "default": "",
                    "description": (
                        "Task-specific query used to select relevant SKILL.md sections "
                        "(for monolithic skills) and references/ modules."
                    ),
                },
                "session_id": {
                    "type": "string",
                    "description": (
                        "Required explicit non-default session/thread identifier (e.g., thread_id). "
                        "Empty or 'default' is rejected."
                    ),
                },
                "max_ref_modules": {"type": "integer", "default": 2, "minimum": 0, "maximum": 20},
                "expected_content_hash": {
                    "type": "string",
                    "description": "Optional expected content_hash from air_search_skills to guard against TOCTOU drift",
                },
                "project_id": {
                    "type": "string",
                    "description": "Optional project identifier for project-scoped overlays",
                },
                "profile_id": {
                    "type": "string",
                    "description": "Optional agent profile identifier for agent-scoped overlays",
                },
                "force_reload": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Set true to bypass session-level idempotent deduplication and reload "
                        "an already-loaded skill."
                    ),
                },
                "full_body": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Set true to return the full un-sliced SKILL.md body even when it exceeds "
                        "the monolith threshold."
                    ),
                },
            },
            "required": ["skill_id", "session_id"],
        },
    },
    {
        "name": "air_session_status",
        "description": (
            "Return session state, loaded skills, index revision, Ollama health, and "
            "policy_status (changed/removed SHA-256 fingerprint diff for shared policies) "
            "so agents can verify after context compaction whether policy files changed "
            "without re-reading unchanged files."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "default": "default"},
            },
        },
    },
    {
        "name": "air_sync_skills",
        "description": (
            "Synchronize skills from the configured source_skills_dir into the registry and search index."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "skill_id": {
                    "type": "string",
                    "description": "Optional specific skill identifier to sync",
                },
                "trust_new": {
                    "type": "boolean",
                    "default": False,
                    "description": "Activate newly discovered skills instead of leaving them staged",
                },
                "force": {
                    "type": "boolean",
                    "default": True,
                    "description": "Bypass throttle and mtime cache to force re-hashing",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "Preview sync changes without writing to registry or index",
                },
            },
        },
    },
    {
        "name": "air_evaluate_policy",
        "description": (
            "Evaluate Schema v1 policies against typed facts and active capability registry."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "facts": {
                    "type": "object",
                    "description": "Typed fact key-value mapping for policy predicate evaluation",
                },
                "host_authorized": {
                    "type": "boolean",
                    "default": True,
                    "description": "Whether the host authorizes the requested operation",
                },
                "extra_capabilities": {
                    "type": "object",
                    "description": "Optional mapping of capability -> list of direct tool/implementation IDs",
                },
            },
            "required": ["facts"],
        },
    },
]


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class AIRMcpServer:
    """Zero-dependency JSON-RPC 2.0 stdio MCP server backed by AIRCore."""

    def __init__(self, core: AIRCore, server_version: str = "0.1.0") -> None:
        self.core = core
        self.server_version = server_version
        self._initialized = False

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single parsed JSON-RPC 2.0 request/notification."""
        if not isinstance(msg, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }

        req_id = msg.get("id")
        has_id = "id" in msg and req_id is not None
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if not isinstance(method, str):
            if not has_id:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Missing method"},
            }

        # Notifications (no id)
        if method == "notifications/initialized" or (method.startswith("notifications/") and not has_id):
            if method == "notifications/initialized":
                self._initialized = True
            return None

        if method == "initialize":
            result = {
                "protocolVersion": _SERVER_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "air-runtime",
                    "version": self.server_version,
                },
            }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _TOOLS_SCHEMA}}

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid tools/call params"},
                }
            tool_result = self._dispatch_tool(tool_name, arguments)
            return {"jsonrpc": "2.0", "id": req_id, "result": tool_result}

        if not has_id:
            return None

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "air_search_skills":
                payload = self._tool_search_skills(args)
            elif name == "air_load_skill":
                payload = self._tool_load_skill(args)
            elif name == "air_session_status":
                payload = self._tool_session_status(args)
            elif name == "air_sync_skills":
                payload = self._tool_sync_skills(args)
            elif name == "air_evaluate_policy":
                payload = self._tool_evaluate_policy(args)
            else:
                return {
                    "content": [{"type": "text", "text": json.dumps({"error": f"Unknown tool: {name}"})}],
                    "isError": True,
                }
            return {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "isError": False,
            }
        except Exception as exc:
            err_payload: dict[str, Any] = {
                "error": str(exc),
                "error_type": type(exc).__name__,
            }
            escalation_skill = getattr(exc, "escalation_skill", None)
            if escalation_skill:
                err_payload["escalation_skill"] = escalation_skill
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(err_payload, ensure_ascii=False),
                    }
                ],
                "isError": True,
            }

    def _tool_search_skills(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query must be a non-empty string")
        raw_tags = args.get("profile_tags")
        strict_profile = bool(args.get("strict_profile", False))
        profile: AgentProfile | None = None
        if isinstance(raw_tags, list) and raw_tags:
            profile = AgentProfile(
                profile_id="mcp",
                name="mcp",
                domain_tags=[str(t) for t in raw_tags],
                allow_out_of_profile=not strict_profile,
                strict_profile=strict_profile,
            )
        top_k = int(args.get("top_k") or 5)
        allow_fts_fallback = bool(args.get("allow_fts_fallback", True))
        raw_mod_retrieval = args.get("enable_module_retrieval")
        enable_module_retrieval: bool | None = (
            None if raw_mod_retrieval is None else bool(raw_mod_retrieval)
        )

        sync_summary = None
        if self.core.source_skills_dirs:
            sync_summary = self.core.sync_from_source_dir(trust_new=False, force=False)

        search_res, decision = self.core.search(
            query=query,
            top_k=top_k,
            profile=profile,
            allow_fts_fallback=allow_fts_fallback,
            sync_if_needed=True,
            enable_module_retrieval=enable_module_retrieval,
        )
        candidates = [
            {
                "skill_id": c.skill_id,
                "version": c.version,
                "name": c.name,
                "description": c.description,
                "state": c.state.value,
                "score": round(c.score, 6),
                "dense_score": round(c.dense_score, 6) if c.dense_score is not None else None,
                "lexical_rank": c.lexical_rank,
                "dense_rank": c.dense_rank,
                "matched_via": list(c.matched_via),
                "domain_tags": list(c.domain_tags),
                "content_hash": c.content_hash,
            }
            for c in search_res.candidates
        ]
        response: dict[str, Any] = {
            "verdict": decision.outcome.value,
            "search_status": search_res.status,
            "degraded_mode": decision.degraded_mode,
            "index_revision": search_res.index_revision,
            "error_detail": search_res.error_detail,
            "primary": (
                {
                    "skill_id": decision.primary.skill_id,
                    "version": decision.primary.version,
                    "score": round(decision.primary.score, 6),
                    "dense_score": (
                        round(decision.primary.dense_score, 6)
                        if decision.primary.dense_score is not None
                        else None
                    ),
                    "lexical_rank": decision.primary.lexical_rank,
                    "dense_rank": decision.primary.dense_rank,
                }
                if decision.primary is not None
                else None
            ),
            "supporting": [
                {
                    "skill_id": s.skill_id,
                    "version": s.version,
                    "score": round(s.score, 6),
                    "dense_score": (
                        round(s.dense_score, 6) if s.dense_score is not None else None
                    ),
                    "lexical_rank": s.lexical_rank,
                    "dense_rank": s.dense_rank,
                }
                for s in decision.supporting
            ],
            "candidates": candidates,
            "policy_blocks": list(decision.policy_blocks),
            "rejection_reasons": list(decision.rejection_reasons),
            "escalation_skill": decision.escalation_skill,
            "escalation_reason": decision.escalation_reason,
        }
        if sync_summary is not None and (
            sync_summary.updated_active
            or sync_summary.new_staged
            or sync_summary.new_activated
        ):
            response["auto_sync"] = {
                "updated_active": list(sync_summary.updated_active),
                "new_staged": list(sync_summary.new_staged),
                "new_activated": list(sync_summary.new_activated),
                "errors": list(sync_summary.errors),
                "elapsed_ms": round(sync_summary.elapsed_ms, 2),
            }
        if sync_summary is not None and sync_summary.errors:
            response["auto_sync_errors"] = list(sync_summary.errors)
        return response

    def _tool_load_skill(self, args: dict[str, Any]) -> dict[str, Any]:
        skill_id = str(args.get("skill_id") or "").strip()
        if not skill_id:
            raise ValueError("skill_id must be a non-empty string")
        version = str(args["version"]) if args.get("version") else None
        query = str(args.get("query") or "")
        raw_sid = args.get("session_id")
        session_id = validate_session_id(raw_sid if isinstance(raw_sid, str) else None)
        max_ref_modules = int(args.get("max_ref_modules") if args.get("max_ref_modules") is not None else 2)
        expected_content_hash = (
            str(args["expected_content_hash"]) if args.get("expected_content_hash") else None
        )
        project_id = str(args["project_id"]) if args.get("project_id") else None
        profile_id = str(args["profile_id"]) if args.get("profile_id") else None
        profile = (
            AgentProfile(profile_id=profile_id, name=profile_id)
            if profile_id is not None
            else None
        )
        force_reload = bool(args.get("force_reload", False))
        full_body = bool(args.get("full_body", False))

        if self.core.source_skills_dirs:
            self.core.sync_from_source_dir(trust_new=False, force=False)

        try:
            load_res, state, trace_ids = self.core.load_skill(
                skill_id=skill_id,
                version=version,
                query=query,
                session_id=session_id,
                max_ref_modules=max_ref_modules,
                expected_content_hash=expected_content_hash,
                project_id=project_id,
                profile=profile,
                force_reload=force_reload,
                full_body=full_body,
            )
        except SkillNotFoundError as exc:
            raise ValueError(str(exc)) from exc

        skills_out = [
            {
                "skill_id": sk.skill_id,
                "version": sk.version,
                "content_hash": sk.content_hash,
                "name": sk.name,
                "description": sk.description,
                "body": sk.body,
                "loaded_modules": [
                    {
                        "relative_path": m.relative_path,
                        "heading": m.heading,
                        "byte_size": m.byte_size,
                        "content_hash": m.content_hash,
                        "text": m.text,
                    }
                    for m in sk.loaded_modules
                ],
                "skipped_modules_count": sk.skipped_modules_count,
                "loaded_chars": sk.loaded_chars,
                "full_skill_chars": sk.full_skill_chars,
                "saved_chars": sk.saved_chars,
                "reduction_pct": round(sk.reduction_pct, 2),
                "loaded_sha256": sk.loaded_sha256,
                "section_headings": list(sk.section_headings),
            }
            for sk in load_res.skills
        ]
        if load_res.already_loaded and load_res.skills:
            primary = load_res.skills[0]
            return {
                "already_loaded": True,
                "skill_id": primary.skill_id,
                "version": primary.version,
                "content_hash": primary.content_hash,
                "session_id": state.session_id,
                "generation": state.generation,
                "body": "",
                "section_headings": list(primary.section_headings),
                "message": "Already loaded in this session; no reload needed.",
                "skills": skills_out,
                "total_loaded_chars": 0,
                "total_full_chars": load_res.total_full_chars,
                "saved_chars": load_res.saved_chars,
                "reduction_pct": round(load_res.reduction_pct, 2),
                "trace_ids": trace_ids,
            }
        return {
            "session_id": state.session_id,
            "generation": state.generation,
            "skills": skills_out,
            "total_loaded_chars": load_res.total_loaded_chars,
            "total_full_chars": load_res.total_full_chars,
            "saved_chars": load_res.saved_chars,
            "reduction_pct": round(load_res.reduction_pct, 2),
            "trace_ids": trace_ids,
        }

    def _tool_session_status(self, args: dict[str, Any]) -> dict[str, Any]:
        session_id = str(args.get("session_id") or "default")
        policy_status = self.core.check_shared_policies(session_id)
        state = self.core.session_store.load(session_id)
        core_status = self.core.status()
        return {
            "session": state.to_dict(),
            "index_revision": core_status["index"]["index_revision"],
            "embeddings": core_status["embeddings"],
            "registry": core_status["registry"],
            "policy_status": policy_status,
        }

    def _tool_sync_skills(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_skill_id = args.get("skill_id")
        skill_id = str(raw_skill_id).strip() if raw_skill_id else None
        trust_new = bool(args.get("trust_new", False))
        force = bool(args.get("force", True))
        dry_run = bool(args.get("dry_run", False))
        summary = self.core.sync_from_source_dir(
            skill_id=skill_id or None,
            trust_new=trust_new,
            force=force,
            dry_run=dry_run,
        )
        payload = summary.to_dict()
        payload["source_skills_dir"] = (
            str(self.core.source_skills_dir)
            if self.core.source_skills_dir is not None
            else None
        )
        payload["source_skills_dirs"] = [str(p) for p in self.core.source_skills_dirs]
        return payload

    def _tool_evaluate_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        facts = args.get("facts")
        if not isinstance(facts, dict):
            raise ValueError("facts must be a JSON object")
        host_authorized = bool(args.get("host_authorized", True))
        raw_extra = args.get("extra_capabilities")
        if raw_extra is not None and not isinstance(raw_extra, dict):
            raise ValueError("extra_capabilities must be a JSON object")
        extra_capabilities = (
            {str(k): [str(x) for x in v] for k, v in raw_extra.items() if isinstance(v, list)}
            if raw_extra is not None
            else None
        )
        result = self.core.evaluate_policies(
            facts,
            extra_capabilities=extra_capabilities,
            host_authorized=host_authorized,
        )
        return result.to_dict()

    def serve_stdio(
        self,
        stdin: BinaryIO | TextIO | None = None,
        stdout: BinaryIO | TextIO | None = None,
    ) -> int:
        """Run the synchronous stdio loop supporting both newline and Content-Length framing."""
        raw_in: BinaryIO
        raw_out: BinaryIO

        if stdin is None:
            raw_in = sys.stdin.buffer
        elif isinstance(stdin, io.TextIOBase):
            raw_in = getattr(stdin, "buffer", None) or io.BytesIO(stdin.read().encode("utf-8"))
        else:
            raw_in = stdin  # type: ignore[assignment]

        if stdout is None:
            raw_out = sys.stdout.buffer
        elif isinstance(stdout, io.TextIOBase):
            buf = getattr(stdout, "buffer", None)
            if buf is None:
                return self._serve_text_stream(stdin, stdout)  # type: ignore[arg-type]
            raw_out = buf
        else:
            raw_out = stdout  # type: ignore[assignment]

        while True:
            line = raw_in.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue

            use_content_length = False
            payload_bytes: bytes

            if stripped.lower().startswith(b"content-length:"):
                use_content_length = True
                try:
                    length = int(stripped.split(b":", 1)[1].strip())
                except ValueError:
                    self._write_response(
                        raw_out,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid Content-Length"}},
                        framed=True,
                    )
                    continue
                # Consume remaining headers until blank line
                while True:
                    hdr = raw_in.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                payload_bytes = _read_exact(raw_in, length)
                if len(payload_bytes) < length:
                    break
            else:
                payload_bytes = stripped

            try:
                msg = json.loads(payload_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._write_response(
                    raw_out,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                    framed=use_content_length,
                )
                continue

            resp = self.handle_message(msg)
            if resp is not None:
                self._write_response(raw_out, resp, framed=use_content_length)

        return 0

    def _serve_text_stream(self, stdin: TextIO, stdout: TextIO) -> int:
        while True:
            line = stdin.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            use_content_length = False
            payload_text = stripped
            if stripped.lower().startswith("content-length:"):
                use_content_length = True
                length = int(stripped.split(":", 1)[1].strip())
                while True:
                    hdr = stdin.readline()
                    if not hdr or hdr in ("\r\n", "\n"):
                        break
                payload_text = stdin.read(length)
            try:
                msg = json.loads(payload_text)
            except json.JSONDecodeError as exc:
                resp: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            else:
                resp = self.handle_message(msg)
            if resp is not None:
                encoded = json.dumps(resp, ensure_ascii=False)
                if use_content_length:
                    raw = encoded.encode("utf-8")
                    stdout.write(f"Content-Length: {len(raw)}\r\n\r\n{encoded}")
                else:
                    stdout.write(encoded + "\n")
                stdout.flush()
        return 0

    @staticmethod
    def _write_response(out: BinaryIO, resp: dict[str, Any], framed: bool) -> None:
        raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        if framed:
            header = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
            out.write(header + raw)
        else:
            out.write(raw + b"\n")
        out.flush()
