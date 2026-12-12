"""Codex Desktop / Windows host adapter for AIR Runtime."""

from __future__ import annotations

import tomllib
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


def _discover_skill_dirs(skills_root: Path) -> dict[str, Path]:
    """Discover skill directories containing SKILL.md directly under skills_root."""
    found: dict[str, Path] = {}
    if not skills_root.is_dir():
        return found
    for child in sorted(skills_root.iterdir(), key=lambda p: p.name.lower()):
        if child.is_dir() and (child / "SKILL.md").is_file():
            found[child.name] = child
    return found


def _norm_path_key(path_value: str | Path) -> str:
    return str(Path(path_value).resolve()).replace("\\", "/").lower()


def _toml_escape(value: str | Path) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def _parse_skills_config_selectors(config_toml: Path) -> list[dict[str, Any]]:
    """Parse [[skills.config]] entries from a Codex config.toml file."""
    if not config_toml.is_file():
        return []
    raw = tomllib.loads(config_toml.read_text(encoding="utf-8"))
    skills_section = raw.get("skills")
    if not isinstance(skills_section, dict):
        return []
    entries = skills_section.get("config")
    if not isinstance(entries, list):
        return []
    return [item for item in entries if isinstance(item, dict)]


def _is_skill_enabled(
    skill_name: str,
    skill_dir: Path,
    selectors: Sequence[dict[str, Any]],
) -> bool:
    """Evaluate Codex [[skills.config]] rules (last matching rule wins)."""
    enabled = True
    target_path_key = _norm_path_key(skill_dir)
    target_skill_md_key = _norm_path_key(skill_dir / "SKILL.md")
    name_lower = skill_name.lower()

    for rule in selectors:
        rule_name = rule.get("name")
        rule_path = rule.get("path")
        matched = False
        if isinstance(rule_name, str) and rule_name.strip().lower() == name_lower:
            matched = True
        if isinstance(rule_path, str) and rule_path.strip():
            rk = _norm_path_key(rule_path)
            if rk in (target_path_key, target_skill_md_key):
                matched = True
        if matched and "enabled" in rule:
            enabled = bool(rule["enabled"])
    return enabled


class CodexDesktopAdapter(BaseHostAdapter):
    """Adapter for Codex Desktop / CLI 0.177.3 on Windows."""

    def __init__(self, guard: NativeAuthorityGuard | None = None) -> None:
        super().__init__(guard=guard)

    def capabilities(self) -> HostCapabilityContract:
        return HostCapabilityContract(
            harness=HarnessKind.CODEX_DESKTOP,
            supports_native_discovery=True,
            supports_stdio_mcp=True,
            supports_pre_turn_hook=False,
            supports_workspace_isolation=True,
            discovery_budget_notes=(
                "2% context window default / 8000 chars fallback when window unknown / "
                "10000 token override cap ([skills].max_context_tokens); "
                "pre-turn hook unconfirmed in Codex 0.177.3 (CLI + thin stdio MCP primary)."
            ),
        )

    def verify_isolation(
        self,
        test_root: Path | str,
        expected_skills: Sequence[str] = (),
        home_override: Path | str | None = None,
        codex_home_override: Path | str | None = None,
    ) -> IsolationCheckResult:
        """Verify Codex workspace isolation without relying on CODEX_HOME alone."""
        root = Path(test_root).resolve()
        expected_set = {s.strip() for s in expected_skills if s.strip()}

        workspace_skills = _discover_skill_dirs(root / ".agents" / "skills")
        effective_home = Path(home_override).resolve() if home_override else Path.home().resolve()
        global_skills = _discover_skill_dirs(effective_home / ".agents" / "skills")

        codex_home = (
            Path(codex_home_override).resolve()
            if codex_home_override
            else (effective_home / ".codex")
        )
        config_toml = codex_home / "config.toml"
        if not config_toml.is_file() and (root / ".codex" / "config.toml").is_file():
            config_toml = root / ".codex" / "config.toml"
        selectors = _parse_skills_config_selectors(config_toml)

        visible_skills: list[str] = []
        for name, path in workspace_skills.items():
            if _is_skill_enabled(name, path, selectors):
                visible_skills.append(name)

        leaked_global_skills: list[str] = []
        for name, path in global_skills.items():
            if _is_skill_enabled(name, path, selectors):
                if name not in expected_set:
                    leaked_global_skills.append(name)
                if name not in visible_skills:
                    visible_skills.append(name)

        missing_expected = sorted(expected_set - set(visible_skills))
        codex_home_only_warning = (
            codex_home_override is not None
            and home_override is None
            and len(leaked_global_skills) > 0
        )

        detail_parts: list[str] = [
            f"workspace={root}",
            f"effective_home={effective_home}",
            f"codex_home={codex_home}",
        ]
        if codex_home_only_warning:
            detail_parts.append(
                "CODEX_HOME alone does not isolate HOME/.agents/skills; global skills leaked"
            )
        if leaked_global_skills:
            detail_parts.append(f"leaked_global={leaked_global_skills}")
        if missing_expected:
            detail_parts.append(f"missing_expected={missing_expected}")

        verified = len(leaked_global_skills) == 0 and len(missing_expected) == 0
        if verified:
            detail_parts.append("isolation verified (no unblocked global skill leaks)")

        return IsolationCheckResult(
            verified=verified,
            harness=HarnessKind.CODEX_DESKTOP,
            visible_skills=sorted(visible_skills),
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
    ) -> PreparedDelivery:
        """Build compact Codex delivery payload and validate against NativeAuthorityGuard."""
        payload = format_skill_delivery_block(
            loaded_skills=loaded_skills,
            session_id=session_id,
            canary_token=canary_token,
            harness=HarnessKind.CODEX_DESKTOP,
        )
        guard_result = self.guard.enforce(
            native_rules=native_rules,
            candidate_payload=payload,
            native_sources=native_sources,
        )
        skill_ids = [sk.skill_id for sk in loaded_skills]
        receipt = DeliveryReceipt(
            harness=HarnessKind.CODEX_DESKTOP,
            session_id=session_id,
            exposed_skills=skill_ids,
            loaded_skills=skill_ids,
            native_sources_respected=normalize_native_source_names(native_sources),
            native_bodies_duplicated=guard_result.native_bodies_duplicated,
            canary_token=canary_token,
            canary_verified=False,
            payload_chars=len(payload),
            metadata={"delivery_mode": "cli_or_stdio_mcp"},
        )
        return PreparedDelivery(payload=payload, receipt=receipt, hook_payload=None)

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
        """Generate read-only TOML [mcp_servers.air_skills] snippet for Codex config.toml."""
        py = _toml_escape(python_exe)
        ws = _toml_escape(workspace_dir)
        effective_sources: list[Path] = []
        if source_dirs:
            effective_sources.extend(Path(d) for d in source_dirs)
        if source_dir is not None and Path(source_dir) not in effective_sources:
            effective_sources.append(Path(source_dir))
        if not effective_sources:
            effective_sources = [Path.home() / ".agents" / "skills"]

        args_items = ["-m", "air_runtime", "--root", ws]
        for sdir in effective_sources:
            args_items.extend(["--source-dir", _toml_escape(sdir)])
        args_items.append("mcp-serve")
        args_toml = ", ".join(f'"{item}"' for item in args_items)

        effective_pypath = (
            Path(pythonpath)
            if pythonpath is not None
            else Path(__file__).resolve().parents[2]
        )
        pypath = _toml_escape(effective_pypath)
        return (
            "[mcp_servers.air_skills]\n"
            f'command = "{py}"\n'
            f"args = [{args_toml}]\n\n"
            "[mcp_servers.air_skills.env]\n"
            f'PYTHONPATH = "{pypath}"\n'
            'PYTHONUTF8 = "1"\n'
        )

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
