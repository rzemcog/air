"""Schema v1 Policy Runtime and 4-valued Predicate Engine for AIR.

Provides:
- ``TruthValue``: 4-valued Kleene-extended logic (``TRUE``, ``FALSE``, ``UNKNOWN``, ``ERROR``).
- ``Vocabulary`` / ``FactSchema``: typed fact definitions (``bool``, ``int``, ``float``,
  ``str``, ``list``, ``path``) with canonical normalization preserving both original and
  canonical values, explicit missing -> ``UNKNOWN``, and type mismatch -> ``ERROR``.
- ``JsonLogic4Evaluator``: strict 4-valued portable runtime IR evaluator supporting
  ``and``, ``or``, ``!``, ``==``, ``!=``, ``<``, ``<=``, ``>``, ``>=``, ``in``, ``var``,
  ``missing``, ``norm_path``, ``contains``, and ``size`` with zero IO or arbitrary code execution.
- ``TypedCelCompiler`` & ``TypedCelEvaluator``: safe recursive-descent authoring syntax
  parser/compiler that compiles human-readable CEL-style expressions into ``JsonLogic4`` IR
  and evaluates them with identical 4-valued semantics.
- ``SchemaV1PolicyRule``, ``OperationObligation``, and ``PolicyEngine``: deterministic
  modality evaluation (``REQUIRE``, ``FORBID``, ``PREFER``; ``PERMIT`` intentionally deferred
  with ``UnsupportedModalityError``), capability-decoupled obligation resolution, and
  strict host-authority precedence.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from .models import PolicyModality, Scope


# ---------------------------------------------------------------------------
# 1. Core 4-Valued Logic & Errors
# ---------------------------------------------------------------------------


class TruthValue(str, Enum):
    """Four-valued truth domain for policy predicate evaluation."""

    TRUE = "TRUE"
    FALSE = "FALSE"
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"


class UnsupportedModalityError(ValueError):
    """Raised when a deferred or unsupported modality (such as PERMIT) is used."""


class PolicyCompilationError(ValueError):
    """Raised when a policy rule fails CEL compilation or vocabulary validation."""


class _MissingType:
    def __repr__(self) -> str:
        return "<MISSING>"


MISSING = _MissingType()


@dataclass(frozen=True)
class EvalDiagnostic:
    """Structured diagnostic emitted on evaluation or schema errors."""

    code: str
    message: str
    location: str = ""
    missing_facts: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalResult:
    """Result of evaluating a 4-valued predicate expression."""

    value: TruthValue
    diagnostic: EvalDiagnostic | None = None
    unknown_facts: tuple[str, ...] = ()

    @property
    def is_true(self) -> bool:
        return self.value == TruthValue.TRUE

    @property
    def is_false(self) -> bool:
        return self.value == TruthValue.FALSE

    @property
    def is_unknown(self) -> bool:
        return self.value == TruthValue.UNKNOWN

    @property
    def is_error(self) -> bool:
        return self.value == TruthValue.ERROR


def truth_not(result: EvalResult) -> EvalResult:
    """4-valued logical negation."""
    if result.value == TruthValue.ERROR:
        return result
    if result.value == TruthValue.UNKNOWN:
        return EvalResult(TruthValue.UNKNOWN, unknown_facts=result.unknown_facts)
    if result.value == TruthValue.TRUE:
        return EvalResult(TruthValue.FALSE)
    return EvalResult(TruthValue.TRUE)


def truth_and(left: EvalResult, right: EvalResult) -> EvalResult:
    """4-valued logical conjunction; surfaces ERROR eagerly without masking."""
    if left.value == TruthValue.ERROR:
        return left
    if right.value == TruthValue.ERROR:
        return right
    if left.value == TruthValue.FALSE or right.value == TruthValue.FALSE:
        return EvalResult(TruthValue.FALSE)
    if left.value == TruthValue.UNKNOWN or right.value == TruthValue.UNKNOWN:
        merged = tuple(dict.fromkeys(left.unknown_facts + right.unknown_facts))
        return EvalResult(TruthValue.UNKNOWN, unknown_facts=merged)
    return EvalResult(TruthValue.TRUE)


def truth_or(left: EvalResult, right: EvalResult) -> EvalResult:
    """4-valued logical disjunction; surfaces ERROR eagerly without masking."""
    if left.value == TruthValue.ERROR:
        return left
    if right.value == TruthValue.ERROR:
        return right
    if left.value == TruthValue.TRUE or right.value == TruthValue.TRUE:
        return EvalResult(TruthValue.TRUE)
    if left.value == TruthValue.UNKNOWN or right.value == TruthValue.UNKNOWN:
        merged = tuple(dict.fromkeys(left.unknown_facts + right.unknown_facts))
        return EvalResult(TruthValue.UNKNOWN, unknown_facts=merged)
    return EvalResult(TruthValue.FALSE)


# ---------------------------------------------------------------------------
# 2. Vocabulary, FactSchema & Canonical Normalization
# ---------------------------------------------------------------------------


class FactType(str, Enum):
    """Supported typed fact kinds in Schema v1."""

    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    STR = "str"
    LIST = "list"
    PATH = "path"


def _coerce_fact_type(raw: FactType | str) -> FactType:
    if isinstance(raw, FactType):
        return raw
    norm = str(raw).strip().lower()
    if norm in ("list[str]", "list"):
        return FactType.LIST
    try:
        return FactType(norm)
    except ValueError as exc:
        raise ValueError(f"Unsupported FactType: {raw!r}") from exc


def normalize_path(raw: str) -> str:
    """Normalize Windows/POSIX paths into a canonical forward-slash NFC form."""
    text = unicodedata.normalize("NFC", raw.strip())
    text = text.replace("\\", "/")
    if len(text) >= 2 and text[1] == ":":
        drive = text[:2].lower()
        rest = posixpath.normpath(text[2:])
        if not rest.startswith("/"):
            rest = "/" + rest
        return f"{drive}{rest}"
    return posixpath.normpath(text)


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


@dataclass(frozen=True)
class FactSchema:
    """Schema definition for a single typed fact in a Vocabulary."""

    name: str
    fact_type: FactType
    description: str = ""
    required: bool = False

    def __post_init__(self) -> None:
        if not self.name or not isinstance(self.name, str):
            raise ValueError("FactSchema.name must be a non-empty string")
        object.__setattr__(self, "fact_type", _coerce_fact_type(self.fact_type))


@dataclass(frozen=True)
class NormalizedFact:
    """Resolved fact preserving both its original input and canonical value."""

    name: str
    fact_type: FactType | None
    original: Any
    canonical: Any


def _validate_and_normalize(
    val: Any,
    expected: FactType,
    fact_name: str,
) -> tuple[NormalizedFact | None, EvalDiagnostic | None]:
    if val is MISSING or val is None:
        return None, None
    if expected == FactType.BOOL:
        if not isinstance(val, bool):
            return None, EvalDiagnostic(
                code="TYPE_MISMATCH",
                message=f"Fact '{fact_name}' expected bool, got {type(val).__name__}",
                location=fact_name,
            )
        return NormalizedFact(fact_name, expected, val, val), None
    if expected == FactType.INT:
        if not isinstance(val, int) or isinstance(val, bool):
            return None, EvalDiagnostic(
                code="TYPE_MISMATCH",
                message=f"Fact '{fact_name}' expected int, got {type(val).__name__}",
                location=fact_name,
            )
        return NormalizedFact(fact_name, expected, val, val), None
    if expected == FactType.FLOAT:
        if not _is_number(val):
            return None, EvalDiagnostic(
                code="TYPE_MISMATCH",
                message=f"Fact '{fact_name}' expected float, got {type(val).__name__}",
                location=fact_name,
            )
        return NormalizedFact(fact_name, expected, val, float(val)), None
    if expected == FactType.STR:
        if not isinstance(val, str):
            return None, EvalDiagnostic(
                code="TYPE_MISMATCH",
                message=f"Fact '{fact_name}' expected str, got {type(val).__name__}",
                location=fact_name,
            )
        canonical = unicodedata.normalize("NFC", val)
        return NormalizedFact(fact_name, expected, val, canonical), None
    if expected == FactType.PATH:
        if not isinstance(val, str):
            return None, EvalDiagnostic(
                code="TYPE_MISMATCH",
                message=f"Fact '{fact_name}' expected path, got {type(val).__name__}",
                location=fact_name,
            )
        return NormalizedFact(fact_name, expected, val, normalize_path(val)), None
    if expected == FactType.LIST:
        if not isinstance(val, list):
            return None, EvalDiagnostic(
                code="TYPE_MISMATCH",
                message=f"Fact '{fact_name}' expected list, got {type(val).__name__}",
                location=fact_name,
            )
        canonical_items = [
            unicodedata.normalize("NFC", item) if isinstance(item, str) else item
            for item in val
        ]
        return NormalizedFact(fact_name, expected, list(val), canonical_items), None
    return None, EvalDiagnostic(
        code="TYPE_MISMATCH",
        message=f"Unsupported fact type {expected!r} for '{fact_name}'",
        location=fact_name,
    )


class Vocabulary:
    """Registry of typed FactSchema definitions with canonical normalization."""

    def __init__(
        self,
        schemas: Mapping[str, FactType | str | FactSchema] | Iterable[FactSchema] | None = None,
    ) -> None:
        self._schemas: dict[str, FactSchema] = {}
        if schemas is None:
            return
        if isinstance(schemas, Mapping):
            for name, spec in schemas.items():
                if isinstance(spec, FactSchema):
                    self._schemas[spec.name] = spec
                else:
                    self._schemas[name] = FactSchema(name=name, fact_type=_coerce_fact_type(spec))
        else:
            for spec in schemas:
                self._schemas[spec.name] = spec

    def define(
        self,
        name: str,
        fact_type: FactType | str,
        *,
        description: str = "",
        required: bool = False,
    ) -> FactSchema:
        """Register or replace a fact schema entry."""
        schema = FactSchema(
            name=name,
            fact_type=_coerce_fact_type(fact_type),
            description=description,
            required=required,
        )
        self._schemas[name] = schema
        return schema

    def get(self, name: str) -> FactSchema | None:
        return self._schemas.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self._schemas

    @property
    def schemas(self) -> dict[str, FactSchema]:
        return dict(self._schemas)

    def normalize(
        self,
        facts: Mapping[str, Any],
    ) -> tuple[dict[str, NormalizedFact], list[EvalDiagnostic]]:
        """Validate and normalize all known facts, preserving original and canonical values."""
        normalized: dict[str, NormalizedFact] = {}
        diagnostics: list[EvalDiagnostic] = []
        ctx = FactContext(facts=facts, vocabulary=self)
        for name, schema in self._schemas.items():
            resolved, diag = ctx.resolve_detailed(name)
            if diag is not None:
                diagnostics.append(diag)
            elif resolved is not None:
                normalized[name] = resolved
            elif schema.required:
                diagnostics.append(
                    EvalDiagnostic(
                        code="MISSING_REQUIRED_FACT",
                        message=f"Required fact '{name}' is missing",
                        location=name,
                        missing_facts=(name,),
                    )
                )
        return normalized, diagnostics


@dataclass(frozen=True)
class FactContext:
    """Typed fact store supporting nested dicts, flat dotted keys, and normalization."""

    facts: Mapping[str, Any]
    vocabulary: Vocabulary | None = None

    def _lookup_raw(self, path: str) -> Any:
        if path in self.facts:
            val = self.facts[path]
            return MISSING if val is None else val
        cur: Any = self.facts
        for part in path.split("."):
            if isinstance(cur, Mapping) and part in cur:
                cur = cur[part]
            else:
                return MISSING
        return MISSING if cur is None else cur

    def resolve_detailed(self, path: str) -> tuple[NormalizedFact | None, EvalDiagnostic | None]:
        """Resolve a fact path, returning NormalizedFact (original + canonical) or diagnostic."""
        raw = self._lookup_raw(path)
        if raw is MISSING:
            return None, None
        schema = self.vocabulary.get(path) if self.vocabulary is not None else None
        if schema is not None:
            return _validate_and_normalize(raw, schema.fact_type, path)
        return NormalizedFact(name=path, fact_type=None, original=raw, canonical=raw), None

    def resolve(self, path: str) -> tuple[Any, EvalDiagnostic | None]:
        """Resolve a fact path to its canonical value (or MISSING) and optional diagnostic."""
        norm, diag = self.resolve_detailed(path)
        if diag is not None:
            return MISSING, diag
        if norm is None:
            return MISSING, None
        return norm.canonical, None


def _strict_compare(op: str, left: Any, right: Any, loc: str) -> EvalResult:
    if isinstance(left, EvalResult):
        return left
    if isinstance(right, EvalResult):
        return right
    if left is MISSING or right is MISSING:
        return EvalResult(TruthValue.UNKNOWN)

    if op in ("==", "!="):
        if isinstance(left, bool) != isinstance(right, bool):
            other = right if isinstance(left, bool) else left
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Cannot compare bool and {type(other).__name__} with '{op}'",
                    loc,
                ),
            )
        if not (_is_number(left) and _is_number(right)) and type(left) is not type(right):
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Incompatible types for '{op}': {type(left).__name__} vs {type(right).__name__}",
                    loc,
                ),
            )
        res = (left == right) if op == "==" else (left != right)
        return EvalResult(TruthValue.TRUE if res else TruthValue.FALSE)

    if op in ("<", "<=", ">", ">="):
        if not (_is_number(left) and _is_number(right)) and not (
            isinstance(left, str) and isinstance(right, str)
        ):
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    (
                        f"Ordered comparison '{op}' requires matching numbers or strings, "
                        f"got {type(left).__name__} and {type(right).__name__}"
                    ),
                    loc,
                ),
            )
        if op == "<":
            return EvalResult(TruthValue.TRUE if left < right else TruthValue.FALSE)
        if op == "<=":
            return EvalResult(TruthValue.TRUE if left <= right else TruthValue.FALSE)
        if op == ">":
            return EvalResult(TruthValue.TRUE if left > right else TruthValue.FALSE)
        return EvalResult(TruthValue.TRUE if left >= right else TruthValue.FALSE)

    if op == "in":
        if not isinstance(right, (list, tuple, set, str)):
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Right operand of 'in' must be list/str, got {type(right).__name__}",
                    loc,
                ),
            )
        if isinstance(right, str) and not isinstance(left, str):
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Substring 'in' requires str left operand, got {type(left).__name__}",
                    loc,
                ),
            )
        return EvalResult(TruthValue.TRUE if left in right else TruthValue.FALSE)

    if op == "contains":
        if not isinstance(left, (list, tuple, set, str)):
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Left operand of 'contains' must be list/str, got {type(left).__name__}",
                    loc,
                ),
            )
        if isinstance(left, str) and not isinstance(right, str):
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Substring 'contains' requires str right operand, got {type(right).__name__}",
                    loc,
                ),
            )
        return EvalResult(TruthValue.TRUE if right in left else TruthValue.FALSE)

    return EvalResult(TruthValue.ERROR, EvalDiagnostic("UNKNOWN_OP", f"Unknown op {op!r}", loc))


# ---------------------------------------------------------------------------
# 3. JsonLogic4 Portable IR Evaluator
# ---------------------------------------------------------------------------


_COMPARISON_OPS = frozenset({"==", "!=", "<", "<=", ">", ">=", "in", "contains"})


class JsonLogic4Evaluator:
    """Evaluates JSON-serializable rule trees with strict 4-valued semantics."""

    name = "JsonLogic4"

    def evaluate(self, expr: Any, ctx: FactContext | Mapping[str, Any]) -> EvalResult:
        fact_ctx = ctx if isinstance(ctx, FactContext) else FactContext(facts=ctx)
        val = self._eval_value(expr, fact_ctx, path="$")
        if isinstance(val, EvalResult):
            return val
        if isinstance(val, bool):
            return EvalResult(TruthValue.TRUE if val else TruthValue.FALSE)
        return EvalResult(
            TruthValue.ERROR,
            EvalDiagnostic(
                "NON_BOOL_PREDICATE",
                f"Predicate must evaluate to bool, got {type(val).__name__}",
                "$",
            ),
        )

    def _eval_value(self, node: Any, ctx: FactContext, path: str) -> Any:
        if node is None or isinstance(node, (bool, int, float, str)):
            return node
        if isinstance(node, list):
            items = []
            for idx, item in enumerate(node):
                val = self._eval_value(item, ctx, f"{path}[{idx}]")
                if isinstance(val, EvalResult):
                    return val
                items.append(val)
            return items
        if not isinstance(node, dict) or len(node) != 1:
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic("MALFORMED_NODE", f"Expected single-key operator dict, got {node!r}", path),
            )

        op, arg = next(iter(node.items()))

        if op == "var":
            if not isinstance(arg, str) or not arg:
                return EvalResult(
                    TruthValue.ERROR,
                    EvalDiagnostic("INVALID_VAR", f"var requires non-empty string path, got {arg!r}", path),
                )
            resolved, diag = ctx.resolve(arg)
            if diag is not None:
                return EvalResult(TruthValue.ERROR, diag)
            if resolved is MISSING:
                return EvalResult(TruthValue.UNKNOWN, unknown_facts=(arg,))
            return resolved

        if op == "missing":
            return self._eval_missing(arg, ctx, path)

        if op == "norm_path":
            raw = self._eval_value(arg, ctx, f"{path}.norm_path")
            if isinstance(raw, EvalResult):
                return raw
            if not isinstance(raw, str):
                return EvalResult(
                    TruthValue.ERROR,
                    EvalDiagnostic("TYPE_MISMATCH", f"norm_path expects str, got {type(raw).__name__}", path),
                )
            return normalize_path(raw)

        if op == "size":
            col = self._eval_value(arg, ctx, f"{path}.size")
            if isinstance(col, EvalResult):
                return col
            if not isinstance(col, (list, str)):
                return EvalResult(
                    TruthValue.ERROR,
                    EvalDiagnostic("TYPE_MISMATCH", f"size expects list/str, got {type(col).__name__}", path),
                )
            return len(col)

        if op == "!":
            target = arg[0] if isinstance(arg, list) and len(arg) == 1 else arg
            if isinstance(arg, list) and len(arg) != 1:
                return EvalResult(
                    TruthValue.ERROR,
                    EvalDiagnostic("ARITY_ERROR", "Operator '!' requires 1 argument", path),
                )
            return truth_not(self._eval_bool_child(target, ctx, f"{path}.!"))

        if op == "and":
            if not isinstance(arg, list) or not arg:
                return EvalResult(TruthValue.ERROR, EvalDiagnostic("MALFORMED_AND", "and requires non-empty list", path))
            acc = EvalResult(TruthValue.TRUE)
            for idx, sub in enumerate(arg):
                acc = truth_and(acc, self._eval_bool_child(sub, ctx, f"{path}.and[{idx}]"))
            return acc

        if op == "or":
            if not isinstance(arg, list) or not arg:
                return EvalResult(TruthValue.ERROR, EvalDiagnostic("MALFORMED_OR", "or requires non-empty list", path))
            acc = EvalResult(TruthValue.FALSE)
            for idx, sub in enumerate(arg):
                acc = truth_or(acc, self._eval_bool_child(sub, ctx, f"{path}.or[{idx}]"))
            return acc

        if op in _COMPARISON_OPS:
            if not isinstance(arg, list) or len(arg) != 2:
                return EvalResult(
                    TruthValue.ERROR,
                    EvalDiagnostic("ARITY_ERROR", f"Operator '{op}' requires 2 arguments", path),
                )
            left = self._eval_value(arg[0], ctx, f"{path}.{op}[0]")
            right = self._eval_value(arg[1], ctx, f"{path}.{op}[1]")
            if isinstance(left, EvalResult) and left.is_error:
                return left
            if isinstance(right, EvalResult) and right.is_error:
                return right
            if isinstance(left, EvalResult) and left.is_unknown:
                extra = right.unknown_facts if isinstance(right, EvalResult) else ()
                return EvalResult(TruthValue.UNKNOWN, unknown_facts=tuple(dict.fromkeys(left.unknown_facts + extra)))
            if isinstance(right, EvalResult) and right.is_unknown:
                return EvalResult(TruthValue.UNKNOWN, unknown_facts=right.unknown_facts)
            return _strict_compare(op, left, right, path)

        return EvalResult(TruthValue.ERROR, EvalDiagnostic("UNKNOWN_OP", f"Unsupported operator '{op}'", path))

    def _eval_missing(self, arg: Any, ctx: FactContext, path: str) -> EvalResult | bool:
        if isinstance(arg, str):
            if not arg:
                return EvalResult(
                    TruthValue.ERROR,
                    EvalDiagnostic("INVALID_MISSING", "missing requires non-empty fact path", path),
                )
            paths = [arg]
        elif isinstance(arg, list) and all(isinstance(item, str) and item for item in arg):
            paths = arg
        else:
            return EvalResult(
                TruthValue.ERROR,
                EvalDiagnostic("INVALID_MISSING", f"missing requires str or list[str], got {arg!r}", path),
            )
        for fact_path in paths:
            resolved, diag = ctx.resolve(fact_path)
            if diag is not None:
                return EvalResult(TruthValue.ERROR, diag)
            if resolved is MISSING:
                return True
        return False

    def _eval_bool_child(self, node: Any, ctx: FactContext, path: str) -> EvalResult:
        res = self._eval_value(node, ctx, path)
        if isinstance(res, EvalResult):
            return res
        if isinstance(res, bool):
            return EvalResult(TruthValue.TRUE if res else TruthValue.FALSE)
        return EvalResult(
            TruthValue.ERROR,
            EvalDiagnostic("NON_BOOL_OPERAND", f"Expected bool operand, got {type(res).__name__}", path),
        )


def collect_ir_facts(ir: Any) -> set[str]:
    """Collect all fact paths referenced by ``var`` or ``missing`` nodes in JsonLogic4 IR."""
    facts: set[str] = set()
    if isinstance(ir, list):
        for item in ir:
            facts.update(collect_ir_facts(item))
        return facts
    if not isinstance(ir, dict):
        return facts
    for op, arg in ir.items():
        if op == "var" and isinstance(arg, str):
            facts.add(arg)
        elif op == "missing":
            if isinstance(arg, str):
                facts.add(arg)
            elif isinstance(arg, list):
                for item in arg:
                    if isinstance(item, str):
                        facts.add(item)
        else:
            facts.update(collect_ir_facts(arg))
    return facts


# ---------------------------------------------------------------------------
# 4. TypedCelCompiler & TypedCelEvaluator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Token:
    kind: str
    value: Any
    pos: int


_TOKEN_SPEC = [
    ("SKIP", r"[ \t\r\n]+"),
    ("OP2", r"&&|\|\||==|!=|<=|>="),
    ("OP1", r"[!<>()]|\[|\]|,"),
    ("DOT", r"\."),
    ("FLOAT", r"-?\d+\.\d+"),
    ("INT", r"-?\d+"),
    ("STR", r'"([^"\\]|\\.)*"|\'([^\'\\]|\\.)*\''),
    ("IDENT", r"[A-Za-z_][A-Za-z0-9_]*"),
    ("MISMATCH", r"."),
]
_MASTER_RE = re.compile("|".join(f"(?P<{name}>{pat})" for name, pat in _TOKEN_SPEC))


def _tokenize(src: str) -> list[_Token]:
    tokens: list[_Token] = []
    for match in _MASTER_RE.finditer(src):
        kind = match.lastgroup
        raw = match.group()
        pos = match.start()
        if kind == "SKIP":
            continue
        if kind == "MISMATCH":
            raise SyntaxError(f"Unexpected character {raw!r} at pos {pos}")
        if kind == "INT":
            tokens.append(_Token("INT", int(raw), pos))
        elif kind == "FLOAT":
            tokens.append(_Token("FLOAT", float(raw), pos))
        elif kind == "STR":
            tokens.append(_Token("STR", bytes(raw[1:-1], "utf-8").decode("unicode_escape"), pos))
        elif kind == "IDENT":
            if raw == "true":
                tokens.append(_Token("BOOL", True, pos))
            elif raw == "false":
                tokens.append(_Token("BOOL", False, pos))
            elif raw == "in":
                tokens.append(_Token("IN", "in", pos))
            else:
                tokens.append(_Token("IDENT", raw, pos))
        else:
            tokens.append(_Token(kind or "OP", raw, pos))
    tokens.append(_Token("EOF", None, len(src)))
    return tokens


@dataclass(frozen=True)
class _LiteralNode:
    value: Any
    pos: int


@dataclass(frozen=True)
class _VarNode:
    path: str
    pos: int


@dataclass(frozen=True)
class _ListNode:
    items: tuple[Any, ...]
    pos: int


@dataclass(frozen=True)
class _UnaryNode:
    op: str
    operand: Any
    pos: int


@dataclass(frozen=True)
class _BinaryNode:
    op: str
    left: Any
    right: Any
    pos: int


@dataclass(frozen=True)
class _CallNode:
    func: str
    args: tuple[Any, ...]
    pos: int


class _CelParser:
    def __init__(self, tokens: list[_Token]) -> None:
        self.tokens = tokens
        self.idx = 0

    def peek(self) -> _Token:
        return self.tokens[self.idx]

    def advance(self) -> _Token:
        tok = self.tokens[self.idx]
        self.idx += 1
        return tok

    def expect(self, kind: str, value: Any = None) -> _Token:
        tok = self.peek()
        if tok.kind != kind or (value is not None and tok.value != value):
            raise SyntaxError(f"Expected {kind} {value or ''}, got {tok.kind}({tok.value!r}) at pos {tok.pos}")
        return self.advance()

    def parse(self) -> Any:
        node = self._parse_or()
        if self.peek().kind != "EOF":
            tok = self.peek()
            raise SyntaxError(f"Unexpected trailing token {tok.value!r} at pos {tok.pos}")
        return node

    def _parse_or(self) -> Any:
        node = self._parse_and()
        while self.peek().kind == "OP2" and self.peek().value == "||":
            op = self.advance()
            node = _BinaryNode("||", node, self._parse_and(), op.pos)
        return node

    def _parse_and(self) -> Any:
        node = self._parse_cmp()
        while self.peek().kind == "OP2" and self.peek().value == "&&":
            op = self.advance()
            node = _BinaryNode("&&", node, self._parse_cmp(), op.pos)
        return node

    def _parse_cmp(self) -> Any:
        node = self._parse_unary()
        tok = self.peek()
        if (
            (tok.kind == "OP2" and tok.value in ("==", "!=", "<=", ">="))
            or (tok.kind == "OP1" and tok.value in ("<", ">"))
            or tok.kind == "IN"
        ):
            op = self.advance()
            return _BinaryNode(op.value, node, self._parse_unary(), op.pos)
        return node

    def _parse_unary(self) -> Any:
        if self.peek().kind == "OP1" and self.peek().value == "!":
            op = self.advance()
            return _UnaryNode("!", self._parse_unary(), op.pos)
        return self._parse_primary()

    def _parse_primary(self) -> Any:
        tok = self.peek()
        if tok.kind in ("BOOL", "INT", "FLOAT", "STR"):
            self.advance()
            return _LiteralNode(tok.value, tok.pos)
        if tok.kind == "OP1" and tok.value == "(":
            self.advance()
            inner = self._parse_or()
            self.expect("OP1", ")")
            return inner
        if tok.kind == "OP1" and tok.value == "[":
            self.advance()
            items: list[Any] = []
            if not (self.peek().kind == "OP1" and self.peek().value == "]"):
                items.append(self._parse_or())
                while self.peek().kind == "OP1" and self.peek().value == ",":
                    self.advance()
                    items.append(self._parse_or())
            self.expect("OP1", "]")
            return _ListNode(tuple(items), tok.pos)
        if tok.kind == "IDENT":
            first = self.advance()
            if self.peek().kind == "OP1" and self.peek().value == "(":
                self.advance()
                args: list[Any] = []
                if not (self.peek().kind == "OP1" and self.peek().value == ")"):
                    args.append(self._parse_or())
                    while self.peek().kind == "OP1" and self.peek().value == ",":
                        self.advance()
                        args.append(self._parse_or())
                self.expect("OP1", ")")
                return _CallNode(first.value, tuple(args), first.pos)
            parts = [first.value]
            while self.peek().kind == "DOT":
                self.advance()
                parts.append(self.expect("IDENT").value)
            return _VarNode(".".join(parts), first.pos)
        raise SyntaxError(f"Unexpected token {tok.kind}({tok.value!r}) at pos {tok.pos}")


_WHITELISTED_CEL_FUNCS = frozenset({"norm_path", "contains", "size", "missing"})


class TypedCelCompiler:
    """Compiles safe CEL-style authoring expressions directly into JsonLogic4 IR."""

    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}

    def compile(self, expr: str) -> Any:
        """Parse and compile ``expr`` into a JsonLogic4 IR structure."""
        if not isinstance(expr, str) or not expr.strip():
            raise SyntaxError("CEL expression must be a non-empty string")
        if expr not in self._cache:
            tokens = _tokenize(expr)
            ast = _CelParser(tokens).parse()
            self._cache[expr] = self._to_ir(ast)
        return self._cache[expr]

    def _to_ir(self, node: Any) -> Any:
        if isinstance(node, _LiteralNode):
            return node.value
        if isinstance(node, _VarNode):
            return {"var": node.path}
        if isinstance(node, _ListNode):
            return [self._to_ir(item) for item in node.items]
        if isinstance(node, _UnaryNode):
            return {"!": self._to_ir(node.operand)}
        if isinstance(node, _BinaryNode):
            if node.op == "&&":
                return {"and": self._flatten_logical("&&", node)}
            if node.op == "||":
                return {"or": self._flatten_logical("||", node)}
            return {node.op: [self._to_ir(node.left), self._to_ir(node.right)]}
        if isinstance(node, _CallNode):
            if node.func not in _WHITELISTED_CEL_FUNCS:
                raise SyntaxError(f"Function '{node.func}' is not whitelisted at pos {node.pos}")
            if node.func == "norm_path":
                if len(node.args) != 1:
                    raise SyntaxError(f"norm_path takes 1 argument at pos {node.pos}")
                return {"norm_path": self._to_ir(node.args[0])}
            if node.func == "size":
                if len(node.args) != 1:
                    raise SyntaxError(f"size takes 1 argument at pos {node.pos}")
                return {"size": self._to_ir(node.args[0])}
            if node.func == "contains":
                if len(node.args) != 2:
                    raise SyntaxError(f"contains takes 2 arguments at pos {node.pos}")
                return {"contains": [self._to_ir(node.args[0]), self._to_ir(node.args[1])]}
            if node.func == "missing":
                if len(node.args) != 1:
                    raise SyntaxError(f"missing takes 1 argument at pos {node.pos}")
                arg = node.args[0]
                if isinstance(arg, _VarNode):
                    return {"missing": arg.path}
                if isinstance(arg, _LiteralNode) and isinstance(arg.value, str) and arg.value:
                    return {"missing": arg.value}
                if isinstance(arg, _ListNode):
                    paths: list[str] = []
                    for item in arg.items:
                        if isinstance(item, _VarNode):
                            paths.append(item.path)
                        elif isinstance(item, _LiteralNode) and isinstance(item.value, str) and item.value:
                            paths.append(item.value)
                        else:
                            raise SyntaxError(f"missing list items must be fact paths at pos {node.pos}")
                    return {"missing": paths}
                raise SyntaxError(f"missing expects a fact path or list of paths at pos {node.pos}")
        raise SyntaxError(f"Unsupported AST node {node!r}")

    def _flatten_logical(self, op: str, node: _BinaryNode) -> list[Any]:
        items: list[Any] = []
        if isinstance(node.left, _BinaryNode) and node.left.op == op:
            items.extend(self._flatten_logical(op, node.left))
        else:
            items.append(self._to_ir(node.left))
        if isinstance(node.right, _BinaryNode) and node.right.op == op:
            items.extend(self._flatten_logical(op, node.right))
        else:
            items.append(self._to_ir(node.right))
        return items


class TypedCelEvaluator:
    """Evaluates CEL-style expressions via TypedCelCompiler + JsonLogic4Evaluator."""

    name = "TypedCEL"

    def __init__(self, compiler: TypedCelCompiler | None = None) -> None:
        self._compiler = compiler or TypedCelCompiler()
        self._ir_evaluator = JsonLogic4Evaluator()

    def compile(self, expr: str) -> Any:
        return self._compiler.compile(expr)

    def evaluate(self, expr: str, ctx: FactContext | Mapping[str, Any]) -> EvalResult:
        try:
            ir = self._compiler.compile(expr)
        except SyntaxError as exc:
            return EvalResult(TruthValue.ERROR, EvalDiagnostic("SYNTAX_ERROR", str(exc), expr))
        return self._ir_evaluator.evaluate(ir, ctx)


# ---------------------------------------------------------------------------
# 5. Schema v1 Policy Rules, Obligations & PolicyEngine
# ---------------------------------------------------------------------------


_SCOPE_RANK: dict[str, int] = {
    "global": 10,
    "project": 20,
    "agent": 30,
    "agent_profile": 30,
    "session": 40,
    "session_directive": 40,
    "user": 50,
    "current_user": 50,
}


def _normalize_modality(raw: PolicyModality | Enum | str) -> PolicyModality:
    val = raw.value if isinstance(raw, Enum) else str(raw)
    norm = val.strip().lower()
    if norm == "permit":
        raise UnsupportedModalityError(
            "Modality 'PERMIT' is intentionally deferred in Schema v1; use FORBID/REQUIRE/PREFER."
        )
    try:
        return PolicyModality(norm)
    except ValueError as exc:
        raise UnsupportedModalityError(f"Unsupported policy modality: {raw!r}") from exc


def _scope_priority(scope: Scope | Enum | str) -> int:
    val = scope.value if isinstance(scope, Enum) else str(scope)
    if isinstance(val, int):
        return val
    return _SCOPE_RANK.get(val.strip().lower(), 0)


@dataclass(frozen=True)
class SchemaV1PolicyRule:
    """Schema v1 declarative policy rule."""

    rule_id: str
    scope: Scope | str
    scope_target: str | None
    modality: PolicyModality | str
    operation: str
    capability: str | None = None
    applies_if_ir: dict[str, Any] = field(default_factory=dict)
    applies_if_cel: str | None = None
    source_revision: str = "rev-1"
    reason: str = ""
    host_authority_required: bool = False
    target_candidate: str | None = None

    def __post_init__(self) -> None:
        normalized_modality = _normalize_modality(self.modality)
        object.__setattr__(self, "modality", normalized_modality)


@dataclass(frozen=True)
class OperationObligation:
    """Obligation produced by evaluating a REQUIRE policy rule."""

    rule_id: str
    operation: str
    capability: str | None
    status: str  # "fulfilled" | "violated" | "unresolved" | "blocked"
    candidate_implementations: list[str] = field(default_factory=list)
    evidence_id: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class BlockedOperation:
    """Fail-closed block record for a FORBID or ERROR evaluation."""

    rule_id: str
    operation: str
    truth_value: TruthValue
    reason: str
    diagnostic: EvalDiagnostic | None = None


@dataclass(frozen=True)
class PreferenceRecommendation:
    """Ranking preference produced by a PREFER rule."""

    rule_id: str
    operation: str
    capability: str | None
    target_candidate: str | None
    scope: str
    reason: str


@dataclass(frozen=True)
class PolicyEvaluationResult:
    """Aggregate deterministic output of PolicyEngine.evaluate."""

    allowed: bool
    host_authorized: bool
    obligations: list[OperationObligation] = field(default_factory=list)
    blocked_operations: dict[str, list[BlockedOperation]] = field(default_factory=dict)
    preferences: list[PreferenceRecommendation] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    selected_implementations: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize evaluation result into a JSON-compatible dictionary with truth_trace."""
        blocked_out: dict[str, list[dict[str, Any]]] = {}
        truth_trace: list[dict[str, Any]] = []
        for op, blocks in self.blocked_operations.items():
            items: list[dict[str, Any]] = []
            for b in blocks:
                diag_dict = (
                    {
                        "code": b.diagnostic.code,
                        "message": b.diagnostic.message,
                        "location": b.diagnostic.location,
                        "missing_facts": list(b.diagnostic.missing_facts),
                    }
                    if b.diagnostic is not None
                    else None
                )
                entry = {
                    "rule_id": b.rule_id,
                    "operation": b.operation,
                    "truth_value": b.truth_value.value,
                    "reason": b.reason,
                    "diagnostic": diag_dict,
                }
                items.append(entry)
                truth_trace.append(
                    {
                        "rule_id": b.rule_id,
                        "modality": "forbid",
                        "operation": b.operation,
                        "truth_value": b.truth_value.value,
                        "reason": b.reason,
                    }
                )
            blocked_out[op] = items

        obligations_out: list[dict[str, Any]] = []
        for o in self.obligations:
            obligations_out.append(
                {
                    "rule_id": o.rule_id,
                    "operation": o.operation,
                    "capability": o.capability,
                    "status": o.status,
                    "candidate_implementations": list(o.candidate_implementations),
                    "evidence_id": o.evidence_id,
                    "reason": o.reason,
                }
            )
            truth_trace.append(
                {
                    "rule_id": o.rule_id,
                    "modality": "require",
                    "operation": o.operation,
                    "capability": o.capability,
                    "status": o.status,
                    "reason": o.reason,
                }
            )

        preferences_out: list[dict[str, Any]] = []
        for p in self.preferences:
            preferences_out.append(
                {
                    "rule_id": p.rule_id,
                    "operation": p.operation,
                    "capability": p.capability,
                    "target_candidate": p.target_candidate,
                    "scope": p.scope,
                    "reason": p.reason,
                }
            )
            truth_trace.append(
                {
                    "rule_id": p.rule_id,
                    "modality": "prefer",
                    "operation": p.operation,
                    "capability": p.capability,
                    "target_candidate": p.target_candidate,
                    "reason": p.reason,
                }
            )

        return {
            "allowed": self.allowed,
            "host_authorized": self.host_authorized,
            "blocked_operations": blocked_out,
            "obligations": obligations_out,
            "preferences": preferences_out,
            "selected_implementations": dict(self.selected_implementations),
            "diagnostics": list(self.diagnostics),
            "truth_trace": truth_trace,
        }


class PolicyEngine:
    """Schema v1 deterministic policy compiler and 4-valued runtime evaluator."""

    def __init__(self, vocabulary: Vocabulary | None = None) -> None:
        self.vocabulary = vocabulary
        self._compiler = TypedCelCompiler()
        self._evaluator = JsonLogic4Evaluator()

    def compile_rule(self, rule: SchemaV1PolicyRule) -> SchemaV1PolicyRule:
        """Compile ``applies_if_cel`` to ``applies_if_ir`` if needed and validate against Vocabulary."""
        ir = rule.applies_if_ir
        if not ir:
            if not rule.applies_if_cel:
                raise PolicyCompilationError(
                    f"Rule '{rule.rule_id}' must define either applies_if_ir or applies_if_cel"
                )
            try:
                ir = self._compiler.compile(rule.applies_if_cel)
            except SyntaxError as exc:
                raise PolicyCompilationError(
                    f"Rule '{rule.rule_id}' CEL syntax error: {exc}"
                ) from exc
        elif rule.applies_if_cel:
            try:
                self._compiler.compile(rule.applies_if_cel)
            except SyntaxError as exc:
                raise PolicyCompilationError(
                    f"Rule '{rule.rule_id}' CEL syntax error: {exc}"
                ) from exc

        if self.vocabulary is not None:
            referenced = collect_ir_facts(ir)
            unknown = sorted(path for path in referenced if path not in self.vocabulary)
            if unknown:
                raise PolicyCompilationError(
                    f"Rule '{rule.rule_id}' references undeclared vocabulary facts: {unknown}"
                )

        if ir is rule.applies_if_ir:
            return rule
        return SchemaV1PolicyRule(
            rule_id=rule.rule_id,
            scope=rule.scope,
            scope_target=rule.scope_target,
            modality=rule.modality,
            operation=rule.operation,
            capability=rule.capability,
            applies_if_ir=ir,
            applies_if_cel=rule.applies_if_cel,
            source_revision=rule.source_revision,
            reason=rule.reason,
            host_authority_required=rule.host_authority_required,
            target_candidate=rule.target_candidate,
        )

    def evaluate(
        self,
        rules: Sequence[SchemaV1PolicyRule],
        facts: Mapping[str, Any] | FactContext,
        *,
        capability_registry: Mapping[str, Sequence[str]] | tuple[()] = (),
        host_authorized: bool = True,
        evidence_ids: Mapping[str, str] | None = None,
    ) -> PolicyEvaluationResult:
        """Evaluate rules against typed facts under 4-valued modality semantics."""
        ctx = (
            facts
            if isinstance(facts, FactContext)
            else FactContext(facts=facts, vocabulary=self.vocabulary)
        )
        registry = dict(capability_registry) if capability_registry else {}
        evidence_map = dict(evidence_ids) if evidence_ids else {}

        obligations: list[OperationObligation] = []
        blocked_operations: dict[str, list[BlockedOperation]] = {}
        preferences: list[PreferenceRecommendation] = []
        diagnostics: list[str] = []
        has_blocking_obligation = False

        if not host_authorized:
            diagnostics.append("Host authority denied; AIR never grants or overrides host approval.")

        compiled_rules = [self.compile_rule(rule) for rule in rules]

        # First pass: evaluate predicates and collect FORBID blocks, PREFER rankings, and REQUIRE outcomes.
        require_records: list[tuple[SchemaV1PolicyRule, EvalResult, list[str]]] = []

        for rule in compiled_rules:
            eval_res = self._evaluator.evaluate(rule.applies_if_ir, ctx)
            modality = rule.modality

            if modality == PolicyModality.FORBID:
                if eval_res.value in (TruthValue.TRUE, TruthValue.UNKNOWN, TruthValue.ERROR):
                    if eval_res.value == TruthValue.TRUE:
                        reason = rule.reason or "Operation explicitly forbidden by active rule."
                    elif eval_res.value == TruthValue.UNKNOWN:
                        reason = (
                            f"Fail-closed FORBID: missing facts {eval_res.unknown_facts}."
                        )
                    else:
                        reason = (
                            f"Fail-closed FORBID: evaluation error {eval_res.diagnostic}."
                        )
                    blocked_operations.setdefault(rule.operation, []).append(
                        BlockedOperation(
                            rule_id=rule.rule_id,
                            operation=rule.operation,
                            truth_value=eval_res.value,
                            reason=reason,
                            diagnostic=eval_res.diagnostic,
                        )
                    )
                continue

            if modality == PolicyModality.PREFER:
                if eval_res.value == TruthValue.TRUE:
                    candidate = rule.target_candidate or rule.scope_target
                    preferences.append(
                        PreferenceRecommendation(
                            rule_id=rule.rule_id,
                            operation=rule.operation,
                            capability=rule.capability,
                            target_candidate=candidate,
                            scope=rule.scope.value if isinstance(rule.scope, Enum) else str(rule.scope),
                            reason=rule.reason or "Preference applied to candidate ranking.",
                        )
                    )
                elif eval_res.value == TruthValue.UNKNOWN:
                    diagnostics.append(
                        f"{rule.rule_id}: Safe skip PREFER on UNKNOWN facts {eval_res.unknown_facts}."
                    )
                elif eval_res.value == TruthValue.ERROR:
                    diagnostics.append(
                        f"{rule.rule_id}: Safe skip PREFER on ERROR ({eval_res.diagnostic})."
                    )
                continue

            if modality == PolicyModality.REQUIRE:
                if eval_res.value == TruthValue.FALSE:
                    continue
                candidates = list(registry.get(rule.capability, ())) if rule.capability else []
                require_records.append((rule, eval_res, candidates))

        # Rank candidate implementations per capability using active PREFER recommendations.
        preferred_by_cap: dict[str | None, list[str]] = {}
        sorted_prefs = sorted(
            preferences,
            key=lambda p: _scope_priority(p.scope),
            reverse=True,
        )
        for pref in sorted_prefs:
            if pref.target_candidate:
                preferred_by_cap.setdefault(pref.capability, []).append(pref.target_candidate)

        selected_implementations: dict[str, str] = {}
        for rule, eval_res, candidates in require_records:
            ranked_candidates = list(candidates)
            if ranked_candidates:
                pref_order = preferred_by_cap.get(rule.capability, [])
                ranked_candidates.sort(
                    key=lambda impl_id: (
                        pref_order.index(impl_id) if impl_id in pref_order else len(pref_order),
                    )
                )
                if rule.capability and rule.capability not in selected_implementations:
                    selected_implementations[rule.capability] = ranked_candidates[0]

            op_blocked = (not host_authorized) or (rule.operation in blocked_operations)
            ev_id = evidence_map.get(rule.rule_id) or (
                evidence_map.get(rule.capability) if rule.capability else None
            )

            if eval_res.value == TruthValue.TRUE:
                if op_blocked:
                    status = "blocked"
                    reason = (
                        "Blocked by denied host authority."
                        if not host_authorized
                        else f"Operation '{rule.operation}' blocked by FORBID rule."
                    )
                    has_blocking_obligation = True
                elif ev_id is not None:
                    status = "fulfilled"
                    reason = rule.reason or "Obligation fulfilled with recorded evidence."
                elif rule.capability and capability_registry and not ranked_candidates:
                    status = "violated"
                    reason = f"No registered implementation for required capability '{rule.capability}'."
                    has_blocking_obligation = True
                else:
                    status = "fulfilled" if not rule.host_authority_required or host_authorized else "blocked"
                    reason = rule.reason or "Active obligation ready via capability implementations."
                obligations.append(
                    OperationObligation(
                        rule_id=rule.rule_id,
                        operation=rule.operation,
                        capability=rule.capability,
                        status=status,
                        candidate_implementations=ranked_candidates,
                        evidence_id=ev_id,
                        reason=reason,
                    )
                )
            else:
                # REQUIRE + UNKNOWN or ERROR -> unresolved obligation (blocks completion)
                has_blocking_obligation = True
                if eval_res.value == TruthValue.UNKNOWN:
                    reason = f"Unresolved obligation: missing facts {eval_res.unknown_facts}."
                else:
                    reason = f"Unresolved obligation due to evaluation error: {eval_res.diagnostic}."
                obligations.append(
                    OperationObligation(
                        rule_id=rule.rule_id,
                        operation=rule.operation,
                        capability=rule.capability,
                        status="unresolved",
                        candidate_implementations=ranked_candidates,
                        evidence_id=None,
                        reason=reason,
                    )
                )

        allowed = host_authorized and not blocked_operations and not has_blocking_obligation
        return PolicyEvaluationResult(
            allowed=allowed,
            host_authorized=host_authorized,
            obligations=obligations,
            blocked_operations=blocked_operations,
            preferences=preferences,
            diagnostics=diagnostics,
            selected_implementations=selected_implementations,
        )
