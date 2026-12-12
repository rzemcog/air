"""Antigravity host adapter for AIR Runtime."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..loader import LoadedSkill
from ..models import PolicyRule
from .base import (
    BaseHostAdapter,
    DeliveryReceipt,
    HarnessKind,
    HostCapabilityContract,
    IsolationCheckResult,
    NativeAuthorityGuard,
    PreparedDelivery,
    format_skill_delivery_block,
    normalize_native_source_names,
)


def _discover_skill_names(skills_root: Path) -> list[str]:
    if not skills_root.is_dir():
        return []
    return sorted(
        child.name
        for child in skills_root.iterdir()
        if child.is_dir() and (child / "SKILL.md").is_file()
    )


def _matches_literal_filter(skill_name: str, skill_path: Path, patterns: Sequence[str]) -> bool:
    """Match Antigravity literal string / path-suffix filters (no regex/wildcards)."""
    path_posix = str(skill_path).replace("\\", "/")
    for raw_pat in patterns:
        pat = str(raw_pat).strip().replace("\\", "/")
        if not pat:
            continue
        if skill_name == pat or path_posix == pat or path_posix.endswith(f"/{pat}") or path_posix.endswith(pat):
            return True
    return False


def _filter_skills_from_entry(entry: Mapping[str, Any], base_dir: Path) -> list[str]:
    """Resolve skills from a skills.json entry with include_only/exclude."""
    raw_path = str(entry.get("path") or "").strip()
    if not raw_path:
        return []
    resolved = Path(raw_path).expanduser()
    if not resolved.is_absolute():
        resolved = (base_dir / resolved).resolve()
    names = _discover_skill_names(resolved)
    include_only = entry.get("include_only")
    exclude = entry.get("exclude")

    result: list[str] = []
    for name in names:
        skill_path = resolved / name
        if isinstance(include_only, list) and include_only:
            if not _matches_literal_filter(name, skill_path, include_only):
                continue
        if isinstance(exclude, list) and exclude:
            if _matches_literal_filter(name, skill_path, exclude):
                continue
        result.append(name)
    return result


class AntigravityAdapter(BaseHostAdapter):
    """Adapter for Google Antigravity harness."""

    def __init__(self, guard: NativeAuthorityGuard | None = None) -> None:
        super().__init__(guard=guard)

    def capabilities(self) -> HostCapabilityContract:
        return HostCapabilityContract(
            harness=HarnessKind.ANTIGRAVITY,
            supports_native_discovery=True,
            supports_stdio_mcp=True,
            supports_pre_turn_hook=True,
            supports_workspace_isolation=True,
            discovery_budget_notes=(
                "Separate customization budget from defaultRulesBudget = 20000 tokens "
                "(24 KB per rules file); historical truncation/exclusion observed on large "
                "skill catalogs; supports SessionStart/PreInvocation command hooks and stdio MCP."
            ),
        )

    def verify_isolation(
        self,
        test_root: Path | str,
        expected_skills: Sequence[str] = (),
        global_skills_dir: Path | str | None = None,
    ) -> IsolationCheckResult:
        """Inspect workspace .agents/skills.json and .agents/skills/ for global leak risk."""
        root = Path(test_root).resolve()
        agents_dir = root / ".agents"
        skills_json_path = agents_dir / "skills.json"
        workspace_skills_dir = agents_dir / "skills"
        expected_set = {s.strip() for s in expected_skills if s.strip()}

        effective_global_dir = (
            Path(global_skills_dir).resolve()
            if global_skills_dir is not None
            else (Path.home() / ".agents" / "skills").resolve()
        )
        global_skills = _discover_skill_names(effective_global_dir)

        visible_set: set[str] = set(_discover_skill_names(workspace_skills_dir))
        detail_parts: list[str] = [f"workspace={root}"]

        inherits_ambiguous = False
        inherits_blocks_global = False

        if skills_json_path.is_file():
            try:
                data = json.loads(skills_json_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                return IsolationCheckResult(
                    verified=False,
                    harness=HarnessKind.ANTIGRAVITY,
                    visible_skills=sorted(visible_set),
                    leaked_global_skills=global_skills,
                    details=f"Invalid .agents/skills.json: {exc}",
                )

            entries = data.get("entries")
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, Mapping):
                        visible_set.update(_filter_skills_from_entry(entry, agents_dir))

            if "inherits" not in data or data.get("inherits") in (None, [], {}):
                inherits_ambiguous = True
                detail_parts.append(
                    "ambiguity: 'inherits' is omitted or empty in .agents/skills.json; "
                    "global ~/.gemini/config/skills.json discovery may still run"
                )
            else:
                inherits_val = data["inherits"]
                inherits_list = (
                    inherits_val if isinstance(inherits_val, list) else [inherits_val]
                )
                global_filtered: set[str] = set()
                for inh in inherits_list:
                    if isinstance(inh, Mapping):
                        global_filtered.update(_filter_skills_from_entry(inh, agents_dir))
                visible_set.update(global_filtered)
                inherits_blocks_global = True
        else:
            inherits_ambiguous = True
            detail_parts.append(
                "ambiguity: .agents/skills.json not found; global ~/.agents/skills discovery is active"
            )

        leaked_global_skills: list[str] = []
        if not inherits_blocks_global:
            for gskill in global_skills:
                if gskill not in expected_set:
                    leaked_global_skills.append(gskill)
                visible_set.add(gskill)
        else:
            for gskill in sorted(visible_set - set(_discover_skill_names(workspace_skills_dir))):
                if gskill in global_skills and gskill not in expected_set:
                    leaked_global_skills.append(gskill)

        missing_expected = sorted(expected_set - visible_set)
        if leaked_global_skills:
            detail_parts.append(f"leaked_global={leaked_global_skills}")
        if missing_expected:
            detail_parts.append(f"missing_expected={missing_expected}")

        verified = len(leaked_global_skills) == 0 and len(missing_expected) == 0
        if verified and not inherits_ambiguous:
            detail_parts.append("isolation verified")

        return IsolationCheckResult(
            verified=verified,
            harness=HarnessKind.ANTIGRAVITY,
            visible_skills=sorted(visible_set),
            leaked_global_skills=sorted(leaked_global_skills),
            details="; ".join(detail_parts),
        )

    def prepare_delivery(
        self,
        loaded_skills: Sequence[LoadedSkill],
        native_sources: Mapping[str, str] | Sequence[str],
        session_id: str,
        canary_token: str,
        native_rules: Sequence[str | PolicyRule] | Mapping[str, str] = (),
        include_hook_payload: bool = True,
    ) -> PreparedDelivery:
        """Build Antigravity delivery payload + optional PreInvocation hook JSON."""
        payload = format_skill_delivery_block(
            loaded_skills=loaded_skills,
            session_id=session_id,
            canary_token=canary_token,
            harness=HarnessKind.ANTIGRAVITY,
        )
        guard_result = self.guard.enforce(
            native_rules=native_rules,
            candidate_payload=payload,
            native_sources=native_sources,
        )
        hook_payload = {"systemMessage": payload} if include_hook_payload else None
        skill_ids = [sk.skill_id for sk in loaded_skills]
        receipt = DeliveryReceipt(
            harness=HarnessKind.ANTIGRAVITY,
            session_id=session_id,
            exposed_skills=skill_ids,
            loaded_skills=skill_ids,
            native_sources_respected=normalize_native_source_names(native_sources),
            native_bodies_duplicated=guard_result.native_bodies_duplicated,
            canary_token=canary_token,
            canary_verified=False,
            payload_chars=len(payload),
            metadata={
                "delivery_mode": "pre_invocation_hook" if include_hook_payload else "stdio_mcp",
                "has_hook_payload": include_hook_payload,
            },
        )
        return PreparedDelivery(payload=payload, receipt=receipt, hook_payload=hook_payload)

    def verify_canary(self, model_output: str, canary_token: str) -> bool:
        if not canary_token:
            return False
        return canary_token in model_output

    def generate_mcp_config(
        self,
        python_exe: str | Path,
        workspace_dir: str | Path,
        source_dir: str | Path | None = None,
        pythonpath: str | Path | None = None,
        source_dirs: Sequence[Path | str] | None = None,
    ) -> str:
        """Generate read-only mcp_config.json snippet for Antigravity."""
        effective_sources: list[Path] = []
        if source_dirs:
            effective_sources.extend(Path(d) for d in source_dirs)
        if source_dir is not None and Path(source_dir) not in effective_sources:
            effective_sources.append(Path(source_dir))
        if not effective_sources:
            effective_sources = [Path.home() / ".agents" / "skills"]

        effective_pypath = (
            Path(pythonpath)
            if pythonpath is not None
            else Path(__file__).resolve().parents[2]
        )
        args = ["-m", "air_runtime", "--root", str(workspace_dir)]
        for sdir in effective_sources:
            args.extend(["--source-dir", str(sdir)])
        args.append("mcp-serve")

        config = {
            "mcpServers": {
                "air_skills": {
                    "command": str(python_exe),
                    "args": args,
                    "env": {
                        "PYTHONPATH": str(effective_pypath),
                        "PYTHONUTF8": "1",
                    },
                }
            }
        }
        return json.dumps(config, indent=2) + "\n"

    def generate_hook_config(
        self,
        python_exe: str | Path,
        workspace_dir: str | Path,
    ) -> str:
        """Generate read-only hooks.json snippet for SessionStart / PreInvocation hooks."""
        cmd = f'"{python_exe}" -m air_runtime.cli hook --workspace "{workspace_dir}"'
        config = {
            "hooks": {
                "SessionStart": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": cmd,
                            }
                        ]
                    }
                ],
                "PreInvocation": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": cmd,
                            }
                        ]
                    }
                ],
            }
        }
        return json.dumps(config, indent=2) + "\n"

    def generate_config_snippet(
        self,
        python_exe: str | Path,
        workspace_dir: str | Path,
        source_dir: str | Path | None = None,
        pythonpath: str | Path | None = None,
        source_dirs: Sequence[Path | str] | None = None,
    ) -> str:
        return self.generate_mcp_config(
            python_exe=python_exe,
            workspace_dir=workspace_dir,
            source_dir=source_dir,
            pythonpath=pythonpath,
            source_dirs=source_dirs,
        )
