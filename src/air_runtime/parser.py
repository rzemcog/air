"""Strict Agent Skills parser (pure Python 3.11 stdlib, no PyYAML)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .models import SkillModule, SkillPackage, SkillState

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")


class SkillParseError(ValueError):
    """Raised when a skill directory fails Agent Skills validation."""


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and (
        (value[0] == '"' and value[-1] == '"')
        or (value[0] == "'" and value[-1] == "'")
    ):
        inner = value[1:-1]
        if value[0] == '"':
            inner = (
                inner.replace('\\"', '"')
                .replace("\\n", "\n")
                .replace("\\t", "\t")
                .replace("\\\\", "\\")
            )
        else:
            inner = inner.replace("''", "'")
        return inner
    return value


def _split_inline_list(raw: str) -> list[str]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escape = False
    for ch in inner:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if ch == "\\" and quote == '"':
            buf.append(ch)
            escape = True
            continue
        if ch in ('"', "'"):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            buf.append(ch)
            continue
        if ch == "," and quote is None:
            item = _unquote("".join(buf))
            if item:
                items.append(item)
            buf.clear()
            continue
        buf.append(ch)
    tail = _unquote("".join(buf))
    if tail:
        items.append(tail)
    return items


def _strip_inline_comment(raw: str) -> str:
    quote: str | None = None
    escape = False
    for idx, ch in enumerate(raw):
        if escape:
            escape = False
            continue
        if ch == "\\" and quote == '"':
            escape = True
            continue
        if ch in ('"', "'"):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            continue
        if ch == "#" and quote is None and (idx == 0 or raw[idx - 1].isspace()):
            return raw[:idx].rstrip()
    return raw.rstrip()


def parse_yaml_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter and return (metadata_dict, markdown_body).

    Handles quoted/unquoted scalars, block scalars (| and >), inline lists ([a, b]),
    block lists (- item), and one-level nested mappings without PyYAML.
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    raw_yaml = match.group(1)
    body = text[match.end() :]
    lines = raw_yaml.splitlines()
    data: dict[str, Any] = {}

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue

        # Top-level key: value
        if line[0].isspace() or ":" not in line:
            i += 1
            continue

        key, rest = line.split(":", 1)
        key = key.strip()
        if not key:
            i += 1
            continue

        val_raw = _strip_inline_comment(rest.strip())

        # Block scalar: | or > (with optional chomping indicator -, +)
        if val_raw in ("|", "|-", "|+", ">", ">-", ">+"):
            fold = val_raw.startswith(">")
            block_lines: list[str] = []
            block_indent: int | None = None
            i += 1
            while i < len(lines):
                nxt = lines[i]
                if not nxt.strip():
                    block_lines.append("")
                    i += 1
                    continue
                indent = len(nxt) - len(nxt.lstrip(" "))
                if indent == 0:
                    break
                if block_indent is None:
                    block_indent = indent
                block_lines.append(nxt[min(block_indent, indent) :])
                i += 1
            while block_lines and block_lines[-1] == "":
                block_lines.pop()
            if fold:
                data[key] = " ".join(part.strip() for part in block_lines if part.strip())
            else:
                data[key] = "\n".join(block_lines)
            continue

        # Inline list: [...] or "[...]" / '[...]'
        unquoted_list = _unquote(val_raw).strip()
        if (val_raw.startswith("[") and val_raw.endswith("]")) or (
            len(val_raw) >= 2
            and val_raw[0] == val_raw[-1]
            and val_raw[0] in ('"', "'")
            and unquoted_list.startswith("[")
            and unquoted_list.endswith("]")
        ):
            data[key] = _split_inline_list(unquoted_list)
            i += 1
            continue

        # Empty value: could be a block list or nested dict on following indented lines
        if val_raw == "":
            i += 1
            items: list[str] = []
            nested: dict[str, str] = {}
            while i < len(lines):
                nxt = lines[i]
                nxt_stripped = nxt.strip()
                if not nxt_stripped or nxt_stripped.startswith("#"):
                    i += 1
                    continue
                if not nxt[0].isspace():
                    break
                if nxt_stripped.startswith("- "):
                    items.append(_unquote(_strip_inline_comment(nxt_stripped[2:])))
                elif nxt_stripped == "-":
                    items.append("")
                elif ":" in nxt_stripped:
                    nk, nv = nxt_stripped.split(":", 1)
                    nested[nk.strip()] = _unquote(_strip_inline_comment(nv.strip()))
                i += 1
            if items:
                data[key] = items
            elif nested:
                data[key] = nested
            else:
                data[key] = ""
            continue

        # Simple scalar (or boolean)
        unquoted = _unquote(val_raw)
        if val_raw in ("true", "True"):
            data[key] = True
        elif val_raw in ("false", "False"):
            data[key] = False
        else:
            data[key] = unquoted
        i += 1

    return data, body


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if "," in text:
            return [part.strip() for part in text.split(",") if part.strip()]
        return [text]
    return [str(value).strip()]


def extract_markdown_sections(text: str, rel_path: str = "SKILL.md") -> list[SkillModule]:
    """Split markdown text into SkillModule sections by H1-H3 headings.

    Preserves any leading preamble/invariants before the first heading as section 0.
    """
    lines = text.splitlines(keepends=True)
    sections: list[tuple[str, list[str]]] = []
    current_heading = ""
    current_lines: list[str] = []
    in_fence = False

    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            current_lines.append(line)
            continue

        if not in_fence:
            heading_match = _HEADING_RE.match(line.rstrip("\r\n"))
            if heading_match:
                if current_lines or current_heading:
                    content = "".join(current_lines).strip()
                    if content:
                        sections.append((current_heading, [content]))
                current_heading = heading_match.group(2).strip()
                current_lines = [line]
                continue

        current_lines.append(line)

    tail = "".join(current_lines).strip()
    if tail:
        sections.append((current_heading, [tail]))

    if not sections:
        raw_text = text.strip()
        if raw_text:
            sections.append((Path(rel_path).stem, [raw_text]))

    default_preamble_heading = "Preamble" if rel_path == "SKILL.md" else Path(rel_path).stem
    modules: list[SkillModule] = []
    for heading, chunks in sections:
        section_text = "\n".join(chunks)
        encoded = section_text.encode("utf-8")
        modules.append(
            SkillModule(
                relative_path=rel_path,
                heading=heading or default_preamble_heading,
                byte_size=len(encoded),
                content_hash=hashlib.sha256(encoded).hexdigest(),
                text=section_text,
            )
        )
    return modules


def _extract_markdown_sections(text: str, relative_path: str) -> list[SkillModule]:
    """Backwards-compatible alias for extract_markdown_sections."""
    return extract_markdown_sections(text, rel_path=relative_path)


def _extract_body_headings(body: str) -> list[str]:
    headings: list[str] = []
    in_fence = False
    for line in body.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence:
            match = _HEADING_RE.match(line)
            if match:
                headings.append(match.group(2).strip())
    return headings


def compute_dir_hash(skill_dir: Path) -> tuple[str, list[Path]]:
    """Compute deterministic SHA-256 over all files in skill_dir (sorted relative POSIX paths)."""
    root_resolved = skill_dir.resolve()
    files: list[tuple[str, Path]] = []

    for candidate in skill_dir.rglob("*"):
        if candidate.is_symlink():
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root_resolved):
                raise SkillParseError(f"Symlink escapes skill directory: {candidate}")
        if candidate.is_file():
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root_resolved):
                raise SkillParseError(f"Path traversal outside skill directory: {candidate}")
            rel = resolved.relative_to(root_resolved)
            if ".." in rel.parts:
                raise SkillParseError(f"Path traversal '..' forbidden: {rel}")
            files.append((rel.as_posix(), resolved))

    files.sort(key=lambda item: item[0])
    hasher = hashlib.sha256()
    for rel_posix, abs_path in files:
        hasher.update(rel_posix.encode("utf-8"))
        hasher.update(b"\x00")
        with abs_path.open("rb") as handle:
            while chunk := handle.read(65536):
                hasher.update(chunk)
        hasher.update(b"\x00")

    return hasher.hexdigest(), [abs_path for _, abs_path in files]


def parse_skill_dir(path: Path) -> SkillPackage:
    """Parse and validate an Agent Skills directory into a SkillPackage."""
    skill_dir = Path(path)
    if not skill_dir.exists() or not skill_dir.is_dir():
        raise SkillParseError(f"Skill directory does not exist: {skill_dir}")

    root_resolved = skill_dir.resolve()
    skill_md_path = root_resolved / "SKILL.md"
    if not skill_md_path.is_file():
        raise SkillParseError(f"Missing required SKILL.md in {skill_dir}")

    # Ensure SKILL.md itself doesn't escape via symlink
    if not skill_md_path.resolve().is_relative_to(root_resolved):
        raise SkillParseError("SKILL.md symlink escapes skill directory")

    raw_text = skill_md_path.read_text(encoding="utf-8")
    frontmatter, body = parse_yaml_frontmatter(raw_text)

    name = str(frontmatter.get("name", "")).strip()
    description = str(frontmatter.get("description", "")).strip()
    if not name:
        raise SkillParseError(f"SKILL.md missing required non-empty 'name' in {skill_dir}")
    if not description:
        raise SkillParseError(f"SKILL.md missing required non-empty 'description' in {skill_dir}")
    if ".." in name or "/" in name or "\\" in name:
        raise SkillParseError(f"Invalid skill name (path traversal/separator forbidden): {name!r}")

    content_hash, all_files = compute_dir_hash(root_resolved)

    modules: list[SkillModule] = []
    scripts: list[str] = []
    assets: list[str] = []

    for abs_file in all_files:
        rel_posix = abs_file.relative_to(root_resolved).as_posix()
        if rel_posix.startswith("references/") and rel_posix.endswith(".md"):
            ref_text = abs_file.read_text(encoding="utf-8")
            modules.extend(_extract_markdown_sections(ref_text, rel_posix))
        elif rel_posix.startswith("scripts/"):
            scripts.append(rel_posix)
        elif rel_posix.startswith("assets/"):
            assets.append(rel_posix)

    nested_meta = frontmatter.get("metadata")
    version = str(frontmatter.get("version", "")).strip()
    if not version and isinstance(nested_meta, dict):
        version = str(nested_meta.get("version", "")).strip()
    if not version:
        version = "0.1.0"

    license_id = str(frontmatter.get("license", "") or frontmatter.get("license_id", "")).strip()
    skill_id = str(frontmatter.get("skill_id", "")).strip() or name
    if ".." in skill_id or "/" in skill_id or "\\" in skill_id:
        raise SkillParseError(f"Invalid skill_id: {skill_id!r}")

    body_clean = body.strip()
    body_headings = _extract_body_headings(body)
    body_sections = extract_markdown_sections(body_clean, "SKILL.md") if body_clean else []

    return SkillPackage(
        skill_id=skill_id,
        version=version,
        content_hash=content_hash,
        source_uri="",
        license_id=license_id,
        name=name,
        description=description,
        body=body_clean,
        triggers=_as_str_list(frontmatter.get("triggers")),
        exclusions=_as_str_list(frontmatter.get("exclusions")),
        aliases_ru_en=_as_str_list(frontmatter.get("aliases_ru_en") or frontmatter.get("aliases")),
        dependencies=_as_str_list(frontmatter.get("dependencies")),
        conflicts_with=_as_str_list(
            frontmatter.get("conflicts_with") or frontmatter.get("conflicts")
        ),
        modules=modules,
        body_sections=body_sections,
        scripts=scripts,
        assets=assets,
        state=SkillState.STAGED,
        pinned=False,
        provenance={
            "source_dir": str(root_resolved),
            "body_headings": body_headings,
            "frontmatter": frontmatter,
            "file_count": len(all_files),
        },
    )
