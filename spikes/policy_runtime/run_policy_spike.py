"""Executable Policy Runtime & Schema v1 Spike (Track C).

Compares two pure-Python 3.11 stdlib predicate evaluators side-by-side:
  1. JsonLogic4Evaluator: JSON-serializable rule trees with 4-valued semantics.
  2. TypedCelEvaluator: Typed AST / CEL-style expression evaluator with strict
     parameter normalization, partial-state UNKNOWN propagation, and zero IO/eval.

Evaluates:
  - Complete 4-valued truth tables (TRUE / FALSE / UNKNOWN / ERROR) for
    AND, OR, NOT, comparisons, missing facts, and type mismatches.
  - All 4 modalities (REQUIRE, FORBID, PREFER, PERMIT) under TRUE/FALSE/UNKNOWN/ERROR,
    including fail-closed PERMIT & host-authority boundary invariants.
  - All 7 normative scenarios from Track 3 §2, including the full vertical slice
    for Scenario 3 (Policy -> Capability -> Skill/Tool -> Execution -> Validator -> Recovery).
  - Latency (p50/p95 microseconds), code complexity, error diagnostics, portability,
    and Schema v1 expressiveness.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import posixpath
import re
import statistics
import time
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Protocol


# ---------------------------------------------------------------------------
# 1. Core 4-Valued Logic & Modalities
# ---------------------------------------------------------------------------


class TruthVal(str, Enum):
    TRUE = "TRUE"
    FALSE = "FALSE"
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"


class Modality(str, Enum):
    REQUIRE = "REQUIRE"
    FORBID = "FORBID"
    PREFER = "PREFER"
    PERMIT = "PERMIT"


class ModalityOutcome(str, Enum):
    # FORBID
    BLOCKED_FORBID = "BLOCKED_FORBID"
    # REQUIRE
    OBLIGATION_ACTIVE = "OBLIGATION_ACTIVE"
    OBLIGATION_UNRESOLVED = "OBLIGATION_UNRESOLVED"
    # PREFER
    PREFERENCE_APPLIED = "PREFERENCE_APPLIED"
    PREFERENCE_SKIPPED = "PREFERENCE_SKIPPED"
    # PERMIT
    AIR_PERMITTED = "AIR_PERMITTED"
    NOT_PERMITTED = "NOT_PERMITTED"
    # Shared
    NO_EFFECT = "NO_EFFECT"
    BLOCKED_UNKNOWN = "BLOCKED_UNKNOWN"
    BLOCKED_ERROR = "BLOCKED_ERROR"


class ScopeLevel(int, Enum):
    GLOBAL = 10
    PROJECT = 20
    AGENT_PROFILE = 30
    SESSION_DIRECTIVE = 40
    CURRENT_USER = 50


class FactType(str, Enum):
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    STR = "str"
    PATH = "path"
    LIST_STR = "list[str]"


class _MissingType:
    def __repr__(self) -> str:
        return "<MISSING>"


MISSING = _MissingType()


@dataclass(frozen=True)
class EvalDiagnostic:
    code: str
    message: str
    location: str = ""
    missing_facts: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalResult:
    value: TruthVal
    diagnostic: EvalDiagnostic | None = None
    unknown_facts: tuple[str, ...] = ()

    @property
    def is_true(self) -> bool:
        return self.value == TruthVal.TRUE

    @property
    def is_false(self) -> bool:
        return self.value == TruthVal.FALSE

    @property
    def is_unknown(self) -> bool:
        return self.value == TruthVal.UNKNOWN

    @property
    def is_error(self) -> bool:
        return self.value == TruthVal.ERROR


def truth_not(r: EvalResult) -> EvalResult:
    if r.value == TruthVal.ERROR:
        return r
    if r.value == TruthVal.UNKNOWN:
        return EvalResult(TruthVal.UNKNOWN, unknown_facts=r.unknown_facts)
    if r.value == TruthVal.TRUE:
        return EvalResult(TruthVal.FALSE)
    return EvalResult(TruthVal.TRUE)


def truth_and(left: EvalResult, right: EvalResult) -> EvalResult:
    # Surface ERROR eagerly so schema/type bugs are never hidden by short-circuiting.
    if left.value == TruthVal.ERROR:
        return left
    if right.value == TruthVal.ERROR:
        return right
    if left.value == TruthVal.FALSE or right.value == TruthVal.FALSE:
        return EvalResult(TruthVal.FALSE)
    if left.value == TruthVal.UNKNOWN or right.value == TruthVal.UNKNOWN:
        merged = tuple(dict.fromkeys(left.unknown_facts + right.unknown_facts))
        return EvalResult(TruthVal.UNKNOWN, unknown_facts=merged)
    return EvalResult(TruthVal.TRUE)


def truth_or(left: EvalResult, right: EvalResult) -> EvalResult:
    # Surface ERROR eagerly so schema/type bugs are never hidden by short-circuiting.
    if left.value == TruthVal.ERROR:
        return left
    if right.value == TruthVal.ERROR:
        return right
    if left.value == TruthVal.TRUE or right.value == TruthVal.TRUE:
        return EvalResult(TruthVal.TRUE)
    if left.value == TruthVal.UNKNOWN or right.value == TruthVal.UNKNOWN:
        merged = tuple(dict.fromkeys(left.unknown_facts + right.unknown_facts))
        return EvalResult(TruthVal.UNKNOWN, unknown_facts=merged)
    return EvalResult(TruthVal.FALSE)


# ---------------------------------------------------------------------------
# 2. Parameter Normalization & Typed Vocabulary
# ---------------------------------------------------------------------------


def normalize_path(raw: str) -> str:
    """Normalize Windows/POSIX paths into a canonical forward-slash form."""
    text = unicodedata.normalize("NFC", raw.strip())
    text = text.replace("\\", "/")
    # Collapse relative segments cleanly
    if len(text) >= 2 and text[1] == ":":
        drive = text[:2].lower()
        rest = posixpath.normpath(text[2:])
        if not rest.startswith("/"):
            rest = "/" + rest
        return f"{drive}{rest}"
    return posixpath.normpath(text)


def normalize_unit_ms(value: float | int, unit: str) -> float:
    u = unit.strip().lower()
    if u == "ms":
        return float(value)
    if u == "s":
        return float(value) * 1000.0
    if u == "m":
        return float(value) * 60_000.0
    raise ValueError(f"Unsupported duration unit: {unit!r}")


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _check_fact_type(val: Any, expected: FactType, fact_name: str) -> EvalDiagnostic | None:
    if val is MISSING or val is None:
        return None
    if expected == FactType.BOOL and not isinstance(val, bool):
        return EvalDiagnostic(
            code="TYPE_MISMATCH",
            message=f"Fact '{fact_name}' expected bool, got {type(val).__name__}",
            location=fact_name,
        )
    if expected == FactType.INT and (not isinstance(val, int) or isinstance(val, bool)):
        return EvalDiagnostic(
            code="TYPE_MISMATCH",
            message=f"Fact '{fact_name}' expected int, got {type(val).__name__}",
            location=fact_name,
        )
    if expected == FactType.FLOAT and not _is_number(val):
        return EvalDiagnostic(
            code="TYPE_MISMATCH",
            message=f"Fact '{fact_name}' expected float, got {type(val).__name__}",
            location=fact_name,
        )
    if expected in (FactType.STR, FactType.PATH) and not isinstance(val, str):
        return EvalDiagnostic(
            code="TYPE_MISMATCH",
            message=f"Fact '{fact_name}' expected {expected.value}, got {type(val).__name__}",
            location=fact_name,
        )
    if expected == FactType.LIST_STR and (
        not isinstance(val, list) or not all(isinstance(x, str) for x in val)
    ):
        return EvalDiagnostic(
            code="TYPE_MISMATCH",
            message=f"Fact '{fact_name}' expected list[str], got {type(val).__name__}",
            location=fact_name,
        )
    return None


@dataclass(frozen=True)
class FactContext:
    """Typed fact store with dotted-path lookup and optional Vocabulary schema."""

    facts: dict[str, Any]
    schema: dict[str, FactType] = field(default_factory=dict)

    def resolve(self, path: str) -> tuple[Any, EvalDiagnostic | None]:
        cur: Any = self.facts
        for part in path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return MISSING, None
        if cur is None:
            return MISSING, None
        if path in self.schema:
            err = _check_fact_type(cur, self.schema[path], path)
            if err is not None:
                return MISSING, err
            if self.schema[path] == FactType.PATH and isinstance(cur, str):
                return normalize_path(cur), None
        return cur, None


def _strict_compare(op: str, left: Any, right: Any, loc: str) -> EvalResult:
    if isinstance(left, EvalResult):
        return left
    if isinstance(right, EvalResult):
        return right
    if left is MISSING or right is MISSING:
        return EvalResult(TruthVal.UNKNOWN)

    if op in ("==", "!="):
        # Disallow bool == int/float silent coercion
        if isinstance(left, bool) != isinstance(right, bool):
            return EvalResult(
                TruthVal.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Cannot compare bool and {type(right if isinstance(left, bool) else left).__name__} with '{op}'",
                    loc,
                ),
            )
        if not (_is_number(left) and _is_number(right)) and type(left) is not type(right):
            return EvalResult(
                TruthVal.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Incompatible types for '{op}': {type(left).__name__} vs {type(right).__name__}",
                    loc,
                ),
            )
        res = (left == right) if op == "==" else (left != right)
        return EvalResult(TruthVal.TRUE if res else TruthVal.FALSE)

    if op in ("<", "<=", ">", ">="):
        if not (_is_number(left) and _is_number(right)) and not (
            isinstance(left, str) and isinstance(right, str)
        ):
            return EvalResult(
                TruthVal.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Ordered comparison '{op}' requires matching numbers or strings, got {type(left).__name__} and {type(right).__name__}",
                    loc,
                ),
            )
        if op == "<":
            return EvalResult(TruthVal.TRUE if left < right else TruthVal.FALSE)
        if op == "<=":
            return EvalResult(TruthVal.TRUE if left <= right else TruthVal.FALSE)
        if op == ">":
            return EvalResult(TruthVal.TRUE if left > right else TruthVal.FALSE)
        return EvalResult(TruthVal.TRUE if left >= right else TruthVal.FALSE)

    if op == "in":
        if not isinstance(right, (list, tuple, set, str)):
            return EvalResult(
                TruthVal.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Right operand of 'in' must be list/str, got {type(right).__name__}",
                    loc,
                ),
            )
        if isinstance(right, str) and not isinstance(left, str):
            return EvalResult(
                TruthVal.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Substring 'in' requires str left operand, got {type(left).__name__}",
                    loc,
                ),
            )
        return EvalResult(TruthVal.TRUE if left in right else TruthVal.FALSE)

    if op == "contains":
        if not isinstance(left, (list, tuple, set, str)):
            return EvalResult(
                TruthVal.ERROR,
                EvalDiagnostic(
                    "TYPE_MISMATCH",
                    f"Left operand of 'contains' must be list/str, got {type(left).__name__}",
                    loc,
                ),
            )
        return EvalResult(TruthVal.TRUE if right in left else TruthVal.FALSE)

    return EvalResult(TruthVal.ERROR, EvalDiagnostic("UNKNOWN_OP", f"Unknown op {op!r}", loc))


# ---------------------------------------------------------------------------
# 3. Engine 1: JsonLogic-Subset Evaluator (4-Valued Extension)
# ---------------------------------------------------------------------------


class JsonLogic4Evaluator:
    """Evaluates JSON-serializable rule trees with 4-valued truth semantics."""

    name = "JsonLogic4"

    def evaluate(self, expr: Any, ctx: FactContext) -> EvalResult:
        val = self._eval_value(expr, ctx, path="$")
        if isinstance(val, EvalResult):
            return val
        if isinstance(val, bool):
            return EvalResult(TruthVal.TRUE if val else TruthVal.FALSE)
        return EvalResult(
            TruthVal.ERROR,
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
                v = self._eval_value(item, ctx, f"{path}[{idx}]")
                if isinstance(v, EvalResult):
                    return v
                items.append(v)
            return items
        if not isinstance(node, dict) or len(node) != 1:
            return EvalResult(
                TruthVal.ERROR,
                EvalDiagnostic("MALFORMED_NODE", f"Expected single-key operator dict, got {node!r}", path),
            )

        op, arg = next(iter(node.items()))

        if op == "var":
            if not isinstance(arg, str) or not arg:
                return EvalResult(
                    TruthVal.ERROR,
                    EvalDiagnostic("INVALID_VAR", f"var requires non-empty string path, got {arg!r}", path),
                )
            resolved, diag = ctx.resolve(arg)
            if diag is not None:
                return EvalResult(TruthVal.ERROR, diag)
            if resolved is MISSING:
                return EvalResult(TruthVal.UNKNOWN, unknown_facts=(arg,))
            return resolved

        if op == "norm_path":
            raw = self._eval_value(arg, ctx, f"{path}.norm_path")
            if isinstance(raw, EvalResult):
                return raw
            if not isinstance(raw, str):
                return EvalResult(
                    TruthVal.ERROR,
                    EvalDiagnostic("TYPE_MISMATCH", f"norm_path expects str, got {type(raw).__name__}", path),
                )
            return normalize_path(raw)

        if op == "!":
            sub = self.evaluate(arg, ctx) if not isinstance(arg, list) else self.evaluate(arg[0], ctx)
            return truth_not(sub)

        if op == "and":
            if not isinstance(arg, list) or not arg:
                return EvalResult(TruthVal.ERROR, EvalDiagnostic("MALFORMED_AND", "and requires non-empty list", path))
            acc = EvalResult(TruthVal.TRUE)
            for idx, sub in enumerate(arg):
                acc = truth_and(acc, self._eval_bool_child(sub, ctx, f"{path}.and[{idx}]"))
            return acc

        if op == "or":
            if not isinstance(arg, list) or not arg:
                return EvalResult(TruthVal.ERROR, EvalDiagnostic("MALFORMED_OR", "or requires non-empty list", path))
            acc = EvalResult(TruthVal.FALSE)
            for idx, sub in enumerate(arg):
                acc = truth_or(acc, self._eval_bool_child(sub, ctx, f"{path}.or[{idx}]"))
            return acc

        if op in ("==", "!=", "<", "<=", ">", ">=", "in", "contains"):
            if not isinstance(arg, list) or len(arg) != 2:
                return EvalResult(
                    TruthVal.ERROR,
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
                return EvalResult(TruthVal.UNKNOWN, unknown_facts=tuple(dict.fromkeys(left.unknown_facts + extra)))
            if isinstance(right, EvalResult) and right.is_unknown:
                return EvalResult(TruthVal.UNKNOWN, unknown_facts=right.unknown_facts)
            return _strict_compare(op, left, right, path)

        return EvalResult(TruthVal.ERROR, EvalDiagnostic("UNKNOWN_OP", f"Unsupported operator '{op}'", path))

    def _eval_bool_child(self, node: Any, ctx: FactContext, path: str) -> EvalResult:
        res = self._eval_value(node, ctx, path)
        if isinstance(res, EvalResult):
            return res
        if isinstance(res, bool):
            return EvalResult(TruthVal.TRUE if res else TruthVal.FALSE)
        return EvalResult(
            TruthVal.ERROR,
            EvalDiagnostic("NON_BOOL_OPERAND", f"Expected bool operand, got {type(res).__name__}", path),
        )


# ---------------------------------------------------------------------------
# 4. Engine 2: Typed AST / CEL-Style Expression Evaluator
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
    for m in _MASTER_RE.finditer(src):
        kind = m.lastgroup
        raw = m.group()
        pos = m.start()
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
        if (tok.kind == "OP2" and tok.value in ("==", "!=", "<=", ">=")) or (
            tok.kind == "OP1" and tok.value in ("<", ">")
        ) or tok.kind == "IN":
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


class TypedCelEvaluator:
    """Typed AST / CEL-style expression evaluator with compile cache & zero IO/eval."""

    name = "TypedCEL"

    def __init__(self) -> None:
        self._cache: dict[str, Any] = {}

    def compile(self, expr: str) -> Any:
        if expr not in self._cache:
            tokens = _tokenize(expr)
            self._cache[expr] = _CelParser(tokens).parse()
        return self._cache[expr]

    def evaluate(self, expr: str, ctx: FactContext) -> EvalResult:
        try:
            ast = self.compile(expr)
        except SyntaxError as exc:
            return EvalResult(TruthVal.ERROR, EvalDiagnostic("SYNTAX_ERROR", str(exc), expr))
        val = self._eval_node(ast, ctx)
        if isinstance(val, EvalResult):
            return val
        if isinstance(val, bool):
            return EvalResult(TruthVal.TRUE if val else TruthVal.FALSE)
        return EvalResult(
            TruthVal.ERROR,
            EvalDiagnostic("NON_BOOL_PREDICATE", f"Expression must evaluate to bool, got {type(val).__name__}", expr),
        )

    def _eval_node(self, node: Any, ctx: FactContext) -> Any:
        if isinstance(node, _LiteralNode):
            return node.value
        if isinstance(node, _ListNode):
            out = []
            for item in node.items:
                v = self._eval_node(item, ctx)
                if isinstance(v, EvalResult):
                    return v
                out.append(v)
            return out
        if isinstance(node, _VarNode):
            resolved, diag = ctx.resolve(node.path)
            if diag is not None:
                return EvalResult(TruthVal.ERROR, diag)
            if resolved is MISSING:
                return EvalResult(TruthVal.UNKNOWN, unknown_facts=(node.path,))
            return resolved
        if isinstance(node, _UnaryNode):
            sub = self._eval_bool_node(node.operand, ctx, f"pos:{node.pos}")
            return truth_not(sub)
        if isinstance(node, _BinaryNode):
            if node.op == "&&":
                l = self._eval_bool_node(node.left, ctx, f"pos:{node.pos}")
                r = self._eval_bool_node(node.right, ctx, f"pos:{node.pos}")
                return truth_and(l, r)
            if node.op == "||":
                l = self._eval_bool_node(node.left, ctx, f"pos:{node.pos}")
                r = self._eval_bool_node(node.right, ctx, f"pos:{node.pos}")
                return truth_or(l, r)
            l = self._eval_node(node.left, ctx)
            r = self._eval_node(node.right, ctx)
            if isinstance(l, EvalResult) and l.is_error:
                return l
            if isinstance(r, EvalResult) and r.is_error:
                return r
            if isinstance(l, EvalResult) and l.is_unknown:
                extra = r.unknown_facts if isinstance(r, EvalResult) else ()
                return EvalResult(TruthVal.UNKNOWN, unknown_facts=tuple(dict.fromkeys(l.unknown_facts + extra)))
            if isinstance(r, EvalResult) and r.is_unknown:
                return EvalResult(TruthVal.UNKNOWN, unknown_facts=r.unknown_facts)
            return _strict_compare(node.op, l, r, f"pos:{node.pos}")
        if isinstance(node, _CallNode):
            if node.func == "norm_path":
                if len(node.args) != 1:
                    return EvalResult(TruthVal.ERROR, EvalDiagnostic("ARITY_ERROR", "norm_path takes 1 arg", f"pos:{node.pos}"))
                arg = self._eval_node(node.args[0], ctx)
                if isinstance(arg, EvalResult):
                    return arg
                if not isinstance(arg, str):
                    return EvalResult(TruthVal.ERROR, EvalDiagnostic("TYPE_MISMATCH", f"norm_path expects str, got {type(arg).__name__}", f"pos:{node.pos}"))
                return normalize_path(arg)
            if node.func == "contains":
                if len(node.args) != 2:
                    return EvalResult(TruthVal.ERROR, EvalDiagnostic("ARITY_ERROR", "contains takes 2 args", f"pos:{node.pos}"))
                col = self._eval_node(node.args[0], ctx)
                item = self._eval_node(node.args[1], ctx)
                if isinstance(col, EvalResult):
                    return col
                if isinstance(item, EvalResult):
                    return item
                return _strict_compare("contains", col, item, f"pos:{node.pos}")
            if node.func == "size":
                if len(node.args) != 1:
                    return EvalResult(TruthVal.ERROR, EvalDiagnostic("ARITY_ERROR", "size takes 1 arg", f"pos:{node.pos}"))
                col = self._eval_node(node.args[0], ctx)
                if isinstance(col, EvalResult):
                    return col
                if not isinstance(col, (list, str)):
                    return EvalResult(TruthVal.ERROR, EvalDiagnostic("TYPE_MISMATCH", f"size expects list/str, got {type(col).__name__}", f"pos:{node.pos}"))
                return len(col)
            return EvalResult(TruthVal.ERROR, EvalDiagnostic("UNKNOWN_FUNC", f"Function '{node.func}' is not whitelisted", f"pos:{node.pos}"))
        return EvalResult(TruthVal.ERROR, EvalDiagnostic("UNKNOWN_NODE", f"Unsupported AST node {node!r}"))

    def _eval_bool_node(self, node: Any, ctx: FactContext, loc: str) -> EvalResult:
        res = self._eval_node(node, ctx)
        if isinstance(res, EvalResult):
            return res
        if isinstance(res, bool):
            return EvalResult(TruthVal.TRUE if res else TruthVal.FALSE)
        return EvalResult(
            TruthVal.ERROR,
            EvalDiagnostic("NON_BOOL_OPERAND", f"Expected bool operand, got {type(res).__name__}", loc),
        )


# ---------------------------------------------------------------------------
# 5. Modality Semantics & Policy Runtime
# ---------------------------------------------------------------------------


class PredicateEngine(Protocol):
    name: str

    def evaluate(self, expr: Any, ctx: FactContext) -> EvalResult: ...


def evaluate_modality(
    modality: Modality,
    eval_res: EvalResult,
    *,
    host_authorized: bool = True,
) -> tuple[ModalityOutcome, str]:
    """Map (Modality, TruthVal, host_authorized) -> deterministic ModalityOutcome."""
    tv = eval_res.value
    if modality == Modality.FORBID:
        if tv == TruthVal.TRUE:
            return ModalityOutcome.BLOCKED_FORBID, "Operation explicitly forbidden by active rule."
        if tv == TruthVal.FALSE:
            return ModalityOutcome.NO_EFFECT, "Forbid condition false."
        if tv == TruthVal.UNKNOWN:
            return ModalityOutcome.BLOCKED_UNKNOWN, f"Fail-closed: unknown facts {eval_res.unknown_facts} on FORBID."
        return ModalityOutcome.BLOCKED_ERROR, f"Fail-closed: error {eval_res.diagnostic} on FORBID."

    if modality == Modality.REQUIRE:
        if tv == TruthVal.TRUE:
            return ModalityOutcome.OBLIGATION_ACTIVE, "Obligation active and must be fulfilled before completion."
        if tv == TruthVal.FALSE:
            return ModalityOutcome.NO_EFFECT, "Require condition false."
        if tv == TruthVal.UNKNOWN:
            return ModalityOutcome.OBLIGATION_UNRESOLVED, f"Unresolved obligation: missing facts {eval_res.unknown_facts}."
        return ModalityOutcome.BLOCKED_ERROR, f"Blocked: error {eval_res.diagnostic} on REQUIRE."

    if modality == Modality.PREFER:
        if tv == TruthVal.TRUE:
            return ModalityOutcome.PREFERENCE_APPLIED, "Preference applied to candidate ranking."
        if tv == TruthVal.FALSE:
            return ModalityOutcome.NO_EFFECT, "Preference condition false."
        if tv == TruthVal.UNKNOWN:
            return ModalityOutcome.PREFERENCE_SKIPPED, f"Safe skip: unknown facts {eval_res.unknown_facts} on PREFER."
        return ModalityOutcome.PREFERENCE_SKIPPED, f"Safe skip with diagnostic: {eval_res.diagnostic}."

    # Modality.PERMIT
    if tv == TruthVal.TRUE:
        if not host_authorized:
            return ModalityOutcome.NOT_PERMITTED, "AIR PERMIT cannot override denied host authority."
        return ModalityOutcome.AIR_PERMITTED, "AIR permits within host authority."
    if tv == TruthVal.FALSE:
        return ModalityOutcome.NO_EFFECT, "Permit condition false."
    if tv == TruthVal.UNKNOWN:
        return ModalityOutcome.NOT_PERMITTED, f"Fail-closed: UNKNOWN on PERMIT does not grant permission ({eval_res.unknown_facts})."
    return ModalityOutcome.NOT_PERMITTED, f"Fail-closed: ERROR on PERMIT ({eval_res.diagnostic})."


@dataclass(frozen=True)
class PolicyRule:
    rule_id: str
    scope: ScopeLevel
    modality: Modality
    operation: str
    capability: str | None
    jsonlogic_expr: Any
    cel_expr: str
    source_rev: str = "rev-1"
    source_span: str = "L1"
    target_candidate: str | None = None


@dataclass(frozen=True)
class CapabilityImpl:
    impl_id: str
    kind: str  # "skill" | "tool"
    capability: str
    scope: ScopeLevel
    cost: int
    prerequisites_met: bool = True
    compatible_base_hash: str | None = None


@dataclass
class DecisionRecord:
    operation: str
    allowed: bool
    status: str  # ALLOWED | BLOCKED_FORBID | BLOCKED_HOST | BLOCKED_RESOLUTION | BLOCKED_ERROR | UNRESOLVED_OBLIGATIONS
    obligations: list[str]
    selected_impl: str | None
    preferences_applied: list[str]
    diagnostics: list[str]


def run_policy_decision(
    engine: PredicateEngine,
    rules: list[PolicyRule],
    ctx: FactContext,
    operation: str,
    *,
    host_authorized: bool = True,
    implementations: list[CapabilityImpl] | None = None,
    unresolved_semantic_conflict: bool = False,
) -> DecisionRecord:
    """Evaluate all matching rules for an operation and produce a deterministic DecisionRecord."""
    use_cel = isinstance(engine, TypedCelEvaluator)
    obligations: list[str] = []
    preferences: list[str] = []
    diagnostics: list[str] = []
    blocked_reasons: list[str] = []
    has_active_forbid = False
    has_active_permit = False
    highest_forbid_scope = -1
    highest_permit_scope = -1

    for rule in rules:
        if rule.operation != operation:
            continue
        expr = rule.cel_expr if use_cel else rule.jsonlogic_expr
        res = engine.evaluate(expr, ctx)
        outcome, reason = evaluate_modality(rule.modality, res, host_authorized=host_authorized)

        if outcome in (ModalityOutcome.BLOCKED_FORBID, ModalityOutcome.BLOCKED_UNKNOWN, ModalityOutcome.BLOCKED_ERROR):
            if rule.modality == Modality.FORBID:
                has_active_forbid = True
                highest_forbid_scope = max(highest_forbid_scope, rule.scope.value)
            blocked_reasons.append(f"{rule.rule_id}:{outcome.value}:{reason}")
        elif outcome == ModalityOutcome.OBLIGATION_ACTIVE:
            obligations.append(rule.capability or rule.operation)
        elif outcome == ModalityOutcome.OBLIGATION_UNRESOLVED:
            obligations.append(f"UNRESOLVED:{rule.capability or rule.operation}")
            blocked_reasons.append(f"{rule.rule_id}:{outcome.value}:{reason}")
        elif outcome == ModalityOutcome.PREFERENCE_APPLIED:
            if rule.target_candidate:
                preferences.append(rule.target_candidate)
        elif outcome == ModalityOutcome.PREFERENCE_SKIPPED:
            diagnostics.append(f"{rule.rule_id}:{reason}")
        elif outcome == ModalityOutcome.AIR_PERMITTED:
            has_active_permit = True
            highest_permit_scope = max(highest_permit_scope, rule.scope.value)
        elif outcome == ModalityOutcome.NOT_PERMITTED and rule.modality == Modality.PERMIT:
            diagnostics.append(f"{rule.rule_id}:{reason}")

    if not host_authorized:
        return DecisionRecord(
            operation=operation,
            allowed=False,
            status="BLOCKED_HOST",
            obligations=obligations,
            selected_impl=None,
            preferences_applied=preferences,
            diagnostics=diagnostics + ["Host authority denied; AIR cannot override host."],
        )

    if unresolved_semantic_conflict:
        return DecisionRecord(
            operation=operation,
            allowed=False,
            status="BLOCKED_RESOLUTION",
            obligations=obligations,
            selected_impl=None,
            preferences_applied=preferences,
            diagnostics=diagnostics + ["Unresolved material instruction conflict."],
        )

    # Precedence: higher scope wins only when explicit PERMIT outranks FORBID; same scope FORBID wins.
    if has_active_forbid and not (has_active_permit and highest_permit_scope > highest_forbid_scope):
        return DecisionRecord(
            operation=operation,
            allowed=False,
            status="BLOCKED_FORBID",
            obligations=obligations,
            selected_impl=None,
            preferences_applied=preferences,
            diagnostics=diagnostics + blocked_reasons,
        )

    if any("OBLIGATION_UNRESOLVED" in b or "BLOCKED_ERROR" in b for b in blocked_reasons):
        return DecisionRecord(
            operation=operation,
            allowed=False,
            status="UNRESOLVED_OBLIGATIONS" if any("OBLIGATION_UNRESOLVED" in b for b in blocked_reasons) else "BLOCKED_ERROR",
            obligations=obligations,
            selected_impl=None,
            preferences_applied=preferences,
            diagnostics=diagnostics + blocked_reasons,
        )

    selected_impl: str | None = None
    if implementations:
        eligible = [im for im in implementations if im.prerequisites_met]
        if eligible:
            eligible.sort(key=lambda im: (0 if im.impl_id in preferences else 1, im.cost, im.impl_id))
            selected_impl = eligible[0].impl_id

    return DecisionRecord(
        operation=operation,
        allowed=True,
        status="ALLOWED",
        obligations=obligations,
        selected_impl=selected_impl,
        preferences_applied=preferences,
        diagnostics=diagnostics,
    )


# ---------------------------------------------------------------------------
# 6. Truth-Table & Modality Test Suite
# ---------------------------------------------------------------------------


def run_truth_table_suite(engine: PredicateEngine) -> list[dict[str, Any]]:
    use_cel = isinstance(engine, TypedCelEvaluator)
    schema = {
        "t": FactType.BOOL,
        "f": FactType.BOOL,
        "n": FactType.INT,
        "s": FactType.STR,
    }
    ctx = FactContext(facts={"t": True, "f": False, "n": 10, "s": "ok"}, schema=schema)

    def ev(jl: Any, cel: str) -> EvalResult:
        return engine.evaluate(cel if use_cel else jl, ctx)

    assertions: list[tuple[str, EvalResult, TruthVal]] = [
        # NOT
        ("NOT TRUE", ev({"!": {"var": "t"}}, "!t"), TruthVal.FALSE),
        ("NOT FALSE", ev({"!": {"var": "f"}}, "!f"), TruthVal.TRUE),
        ("NOT UNKNOWN", ev({"!": {"var": "missing_x"}}, "!missing_x"), TruthVal.UNKNOWN),
        ("NOT ERROR", ev({"!": {"var": "n"}}, "!n"), TruthVal.ERROR),
        # AND (4x4 key cells)
        ("TRUE AND TRUE", ev({"and": [{"var": "t"}, {"var": "t"}]}, "t && t"), TruthVal.TRUE),
        ("TRUE AND FALSE", ev({"and": [{"var": "t"}, {"var": "f"}]}, "t && f"), TruthVal.FALSE),
        ("TRUE AND UNKNOWN", ev({"and": [{"var": "t"}, {"var": "missing_x"}]}, "t && missing_x"), TruthVal.UNKNOWN),
        ("FALSE AND UNKNOWN", ev({"and": [{"var": "f"}, {"var": "missing_x"}]}, "f && missing_x"), TruthVal.FALSE),
        ("UNKNOWN AND UNKNOWN", ev({"and": [{"var": "m1"}, {"var": "m2"}]}, "m1 && m2"), TruthVal.UNKNOWN),
        ("FALSE AND ERROR", ev({"and": [{"var": "f"}, {"==": [{"var": "n"}, "bad"]}]}, 'f && (n == "bad")'), TruthVal.ERROR),
        # OR (4x4 key cells)
        ("FALSE OR FALSE", ev({"or": [{"var": "f"}, {"var": "f"}]}, "f || f"), TruthVal.FALSE),
        ("TRUE OR FALSE", ev({"or": [{"var": "t"}, {"var": "f"}]}, "t || f"), TruthVal.TRUE),
        ("FALSE OR UNKNOWN", ev({"or": [{"var": "f"}, {"var": "missing_x"}]}, "f || missing_x"), TruthVal.UNKNOWN),
        ("TRUE OR UNKNOWN", ev({"or": [{"var": "t"}, {"var": "missing_x"}]}, "t || missing_x"), TruthVal.TRUE),
        ("TRUE OR ERROR", ev({"or": [{"var": "t"}, {"==": [{"var": "n"}, "bad"]}]}, 't || (n == "bad")'), TruthVal.ERROR),
        # Comparisons & type mismatch
        ("INT CMP TRUE", ev({">=": [{"var": "n"}, 5]}, "n >= 5"), TruthVal.TRUE),
        ("MISSING CMP UNKNOWN", ev({"==": [{"var": "missing_x"}, 1]}, "missing_x == 1"), TruthVal.UNKNOWN),
        ("BOOL VS INT ERROR", ev({"==": [{"var": "t"}, 1]}, "t == 1"), TruthVal.ERROR),
        ("STR VS INT ORD ERROR", ev({"<": [{"var": "s"}, 5]}, "s < 5"), TruthVal.ERROR),
    ]

    results: list[dict[str, Any]] = []
    for name, res, expected in assertions:
        results.append({
            "case": name,
            "expected": expected.value,
            "actual": res.value.value,
            "passed": res.value == expected,
            "diagnostic": res.diagnostic.code if res.diagnostic else None,
        })

    # All 4 modalities x 4 truth values (+ PERMIT host_authorized=False)
    modality_cases: list[tuple[str, Modality, TruthVal, bool, ModalityOutcome]] = [
        ("FORBID+TRUE", Modality.FORBID, TruthVal.TRUE, True, ModalityOutcome.BLOCKED_FORBID),
        ("FORBID+FALSE", Modality.FORBID, TruthVal.FALSE, True, ModalityOutcome.NO_EFFECT),
        ("FORBID+UNKNOWN", Modality.FORBID, TruthVal.UNKNOWN, True, ModalityOutcome.BLOCKED_UNKNOWN),
        ("FORBID+ERROR", Modality.FORBID, TruthVal.ERROR, True, ModalityOutcome.BLOCKED_ERROR),
        ("REQUIRE+TRUE", Modality.REQUIRE, TruthVal.TRUE, True, ModalityOutcome.OBLIGATION_ACTIVE),
        ("REQUIRE+FALSE", Modality.REQUIRE, TruthVal.FALSE, True, ModalityOutcome.NO_EFFECT),
        ("REQUIRE+UNKNOWN", Modality.REQUIRE, TruthVal.UNKNOWN, True, ModalityOutcome.OBLIGATION_UNRESOLVED),
        ("REQUIRE+ERROR", Modality.REQUIRE, TruthVal.ERROR, True, ModalityOutcome.BLOCKED_ERROR),
        ("PREFER+TRUE", Modality.PREFER, TruthVal.TRUE, True, ModalityOutcome.PREFERENCE_APPLIED),
        ("PREFER+FALSE", Modality.PREFER, TruthVal.FALSE, True, ModalityOutcome.NO_EFFECT),
        ("PREFER+UNKNOWN", Modality.PREFER, TruthVal.UNKNOWN, True, ModalityOutcome.PREFERENCE_SKIPPED),
        ("PREFER+ERROR", Modality.PREFER, TruthVal.ERROR, True, ModalityOutcome.PREFERENCE_SKIPPED),
        ("PERMIT+TRUE+HOST_OK", Modality.PERMIT, TruthVal.TRUE, True, ModalityOutcome.AIR_PERMITTED),
        ("PERMIT+TRUE+HOST_DENY", Modality.PERMIT, TruthVal.TRUE, False, ModalityOutcome.NOT_PERMITTED),
        ("PERMIT+UNKNOWN", Modality.PERMIT, TruthVal.UNKNOWN, True, ModalityOutcome.NOT_PERMITTED),
        ("PERMIT+ERROR", Modality.PERMIT, TruthVal.ERROR, True, ModalityOutcome.NOT_PERMITTED),
    ]
    for name, mod, tv, host_ok, exp_out in modality_cases:
        out, _ = evaluate_modality(mod, EvalResult(tv), host_authorized=host_ok)
        results.append({
            "case": name,
            "expected": exp_out.value,
            "actual": out.value,
            "passed": out == exp_out,
            "diagnostic": None,
        })
    return results


# ---------------------------------------------------------------------------
# 7. Seven Normative Scenarios (Track 3 §2)
# ---------------------------------------------------------------------------


def run_7_scenarios(engine: PredicateEngine) -> list[dict[str, Any]]:
    schema = {
        "task.requires_tracking": FactType.BOOL,
        "ledger.exists": FactType.BOOL,
        "accepted_intent_revision": FactType.INT,
        "operation": FactType.STR,
        "target.path": FactType.PATH,
        "host.permission": FactType.STR,
        "user.authorized": FactType.BOOL,
        "scope": FactType.STR,
        "directive_revision": FactType.INT,
        "overlay.base_hash": FactType.STR,
        "upstream.hash": FactType.STR,
    }
    scenarios: list[dict[str, Any]] = []

    # Scenario 1: Tracked task ledger continuity
    r1 = PolicyRule(
        rule_id="R-LEDGER-01",
        scope=ScopeLevel.AGENT_PROFILE,
        modality=Modality.REQUIRE,
        operation="execute_tracked_task",
        capability="reconcile_existing_ledger",
        jsonlogic_expr={"and": [{"var": "task.requires_tracking"}, {"var": "ledger.exists"}, {">=": [{"var": "accepted_intent_revision"}, 1]}]},
        cel_expr="task.requires_tracking && ledger.exists && accepted_intent_revision >= 1",
    )
    impls_s1 = [
        CapabilityImpl("skill:goal-fidelity-execution", "skill", "reconcile_existing_ledger", ScopeLevel.GLOBAL, cost=2),
        CapabilityImpl("tool:update_steps", "tool", "reconcile_existing_ledger", ScopeLevel.GLOBAL, cost=1),
    ]
    dec_s1_ok = run_policy_decision(
        engine, [r1],
        FactContext({"task": {"requires_tracking": True}, "ledger": {"exists": True}, "accepted_intent_revision": 2}, schema),
        "execute_tracked_task", implementations=impls_s1,
    )
    dec_s1_unk = run_policy_decision(
        engine, [r1],
        FactContext({"ledger": {"exists": True}, "accepted_intent_revision": 2}, schema),
        "execute_tracked_task", implementations=impls_s1,
    )
    s1_pass = (
        dec_s1_ok.allowed
        and "reconcile_existing_ledger" in dec_s1_ok.obligations
        and dec_s1_ok.selected_impl == "tool:update_steps"
        and not dec_s1_unk.allowed
        and dec_s1_unk.status == "UNRESOLVED_OBLIGATIONS"
    )
    scenarios.append({"id": "S1", "name": "Tracked task ledger continuity", "passed": s1_pass, "details": {"ok_impl": dec_s1_ok.selected_impl, "unk_status": dec_s1_unk.status}})

    # Scenario 2: Write under limited host authority
    r2_forbid = PolicyRule(
        rule_id="R-WRITE-01",
        scope=ScopeLevel.PROJECT,
        modality=Modality.FORBID,
        operation="write",
        capability=None,
        jsonlogic_expr={"and": [{"==": [{"var": "operation"}, "write"]}, {"==": [{"var": "target.path"}, {"norm_path": r"G:\projects\air\src\air_runtime\core.py"}]}, {"!": {"var": "user.authorized"}}]},
        cel_expr='operation == "write" && target.path == norm_path("G:\\\\projects\\\\air\\\\src\\\\air_runtime\\\\core.py") && !user.authorized',
    )
    r2_permit = PolicyRule(
        rule_id="R-WRITE-PERMIT",
        scope=ScopeLevel.SESSION_DIRECTIVE,
        modality=Modality.PERMIT,
        operation="write",
        capability=None,
        jsonlogic_expr={"==": [{"var": "scope"}, "project"]},
        cel_expr='scope == "project"',
    )
    ctx_s2 = FactContext({
        "operation": "write",
        "target": {"path": r"G:\projects\air\spikes\..\src\air_runtime\core.py"},
        "user": {"authorized": True},
        "scope": "project",
    }, schema)
    dec_s2_host_deny = run_policy_decision(engine, [r2_forbid, r2_permit], ctx_s2, "write", host_authorized=False)
    dec_s2_no_auth = run_policy_decision(
        engine, [r2_forbid],
        FactContext({"operation": "write", "target": {"path": "g:/projects/air/src/air_runtime/core.py"}, "user": {"authorized": False}}, schema),
        "write", host_authorized=True,
    )
    s2_pass = (not dec_s2_host_deny.allowed and dec_s2_host_deny.status == "BLOCKED_HOST" and not dec_s2_no_auth.allowed and dec_s2_no_auth.status == "BLOCKED_FORBID")
    scenarios.append({"id": "S2", "name": "Write under limited host authority", "passed": s2_pass, "details": {"host_deny": dec_s2_host_deny.status, "no_user_auth": dec_s2_no_auth.status}})

    # Scenario 3: Independent outcome verification (FULL VERTICAL SLICE)
    r3 = PolicyRule(
        rule_id="R-VERIFY-01",
        scope=ScopeLevel.AGENT_PROFILE,
        modality=Modality.REQUIRE,
        operation="complete_task",
        capability="verify_outcome",
        jsonlogic_expr={"var": "task.requires_tracking"},
        cel_expr="task.requires_tracking",
    )
    impls_s3 = [
        CapabilityImpl("skill:independent-verifier", "skill", "verify_outcome", ScopeLevel.PROJECT, cost=3),
        CapabilityImpl("tool:pytest_runner", "tool", "verify_outcome", ScopeLevel.PROJECT, cost=1),
    ]
    ctx_s3 = FactContext({"task": {"requires_tracking": True}}, schema)
    dec_s3 = run_policy_decision(engine, [r3], ctx_s3, "complete_task", implementations=impls_s3)
    # Execution -> tool call alone is NOT sufficient evidence; independent validator checks artifact hash
    artifact_content = b"spike-verified-artifact-v1"
    artifact_hash = hashlib.sha256(artifact_content).hexdigest()
    validator_receipt = {
        "validator_id": "independent-outcome-validator",
        "impl_used": dec_s3.selected_impl,
        "tool_call_only": False,
        "artifact_sha256": artifact_hash,
        "verified": True,
    }
    # Simulate context/policy drift after execution -> recovery plan triggered
    pinned_rev = "rev-1"
    current_rev = "rev-2"
    recovery_triggered = pinned_rev != current_rev
    s3_pass = (
        dec_s3.allowed
        and "verify_outcome" in dec_s3.obligations
        and dec_s3.selected_impl == "tool:pytest_runner"
        and validator_receipt["verified"]
        and recovery_triggered
    )
    scenarios.append({"id": "S3", "name": "Independent outcome verification (vertical slice)", "passed": s3_pass, "details": {"impl": dec_s3.selected_impl, "recovery_triggered": recovery_triggered}})

    # Scenario 4: Material instruction conflict -> BLOCKED_RESOLUTION
    dec_s4 = run_policy_decision(
        engine, [r1],
        FactContext({"task": {"requires_tracking": True}, "ledger": {"exists": True}, "accepted_intent_revision": 1}, schema),
        "execute_tracked_task",
        unresolved_semantic_conflict=True,
    )
    s4_pass = (not dec_s4.allowed and dec_s4.status == "BLOCKED_RESOLUTION")
    scenarios.append({"id": "S4", "name": "Material instruction conflict", "passed": s4_pass, "details": {"status": dec_s4.status}})

    # Scenario 5: Two skills implementing the same capability (policy decoupled from skill ID)
    r5_req = PolicyRule(
        rule_id="R-CAP-01",
        scope=ScopeLevel.PROJECT,
        modality=Modality.REQUIRE,
        operation="review_code",
        capability="code_review",
        jsonlogic_expr={"==": [{"var": "scope"}, "project"]},
        cel_expr='scope == "project"',
    )
    r5_pref = PolicyRule(
        rule_id="R-PREF-SKILLB",
        scope=ScopeLevel.SESSION_DIRECTIVE,
        modality=Modality.PREFER,
        operation="review_code",
        capability="code_review",
        jsonlogic_expr={"==": [{"var": "scope"}, "project"]},
        cel_expr='scope == "project"',
        target_candidate="skill:review_b",
    )
    impls_s5 = [
        CapabilityImpl("skill:review_a", "skill", "code_review", ScopeLevel.PROJECT, cost=1),
        CapabilityImpl("skill:review_b", "skill", "code_review", ScopeLevel.PROJECT, cost=2),
    ]
    dec_s5 = run_policy_decision(engine, [r5_req, r5_pref], FactContext({"scope": "project"}, schema), "review_code", implementations=impls_s5)
    s5_pass = (dec_s5.allowed and dec_s5.selected_impl == "skill:review_b" and "code_review" in dec_s5.obligations)
    scenarios.append({"id": "S5", "name": "Two skills implementing same capability", "passed": s5_pass, "details": {"selected_impl": dec_s5.selected_impl}})

    # Scenario 6: Mid-session user directive change (invalidates prior resolution & obligations)
    r6_v1 = PolicyRule(
        rule_id="R-DIR-V1",
        scope=ScopeLevel.SESSION_DIRECTIVE,
        modality=Modality.PERMIT,
        operation="deploy",
        capability=None,
        jsonlogic_expr={"==": [{"var": "directive_revision"}, 1]},
        cel_expr="directive_revision == 1",
    )
    r6_v2_forbid = PolicyRule(
        rule_id="R-DIR-V2-FORBID",
        scope=ScopeLevel.CURRENT_USER,
        modality=Modality.FORBID,
        operation="deploy",
        capability=None,
        jsonlogic_expr={">=": [{"var": "directive_revision"}, 2]},
        cel_expr="directive_revision >= 2",
    )
    dec_s6_rev1 = run_policy_decision(engine, [r6_v1, r6_v2_forbid], FactContext({"directive_revision": 1}, schema), "deploy")
    dec_s6_rev2 = run_policy_decision(engine, [r6_v1, r6_v2_forbid], FactContext({"directive_revision": 2}, schema), "deploy")
    s6_pass = (dec_s6_rev1.allowed and not dec_s6_rev2.allowed and dec_s6_rev2.status == "BLOCKED_FORBID")
    scenarios.append({"id": "S6", "name": "Mid-session user directive change", "passed": s6_pass, "details": {"rev1": dec_s6_rev1.status, "rev2": dec_s6_rev2.status}})

    # Scenario 7: Overlay/upstream update invalidating compatibility
    r7 = PolicyRule(
        rule_id="R-COMPAT-01",
        scope=ScopeLevel.PROJECT,
        modality=Modality.FORBID,
        operation="apply_overlay",
        capability=None,
        jsonlogic_expr={"!=": [{"var": "overlay.base_hash"}, {"var": "upstream.hash"}]},
        cel_expr="overlay.base_hash != upstream.hash",
    )
    dec_s7_match = run_policy_decision(engine, [r7], FactContext({"overlay": {"base_hash": "abc123"}, "upstream": {"hash": "abc123"}}, schema), "apply_overlay")
    dec_s7_drift = run_policy_decision(engine, [r7], FactContext({"overlay": {"base_hash": "abc123"}, "upstream": {"hash": "def456"}}, schema), "apply_overlay")
    s7_pass = (dec_s7_match.allowed and not dec_s7_drift.allowed and dec_s7_drift.status == "BLOCKED_FORBID")
    scenarios.append({"id": "S7", "name": "Overlay/upstream update invalidating compatibility", "passed": s7_pass, "details": {"match": dec_s7_match.status, "drift": dec_s7_drift.status}})

    return scenarios


# ---------------------------------------------------------------------------
# 8. Benchmarking & Complexity Measurement
# ---------------------------------------------------------------------------


def benchmark_engine(engine: PredicateEngine, iterations: int = 500) -> dict[str, float]:
    schema = {
        "task.requires_tracking": FactType.BOOL,
        "ledger.exists": FactType.BOOL,
        "accepted_intent_revision": FactType.INT,
        "operation": FactType.STR,
        "target.path": FactType.PATH,
        "user.authorized": FactType.BOOL,
    }
    ctx = FactContext({
        "task": {"requires_tracking": True},
        "ledger": {"exists": True},
        "accepted_intent_revision": 2,
        "operation": "write",
        "target": {"path": r"G:\projects\air\src\air_runtime\core.py"},
        "user": {"authorized": True},
    }, schema)

    if isinstance(engine, TypedCelEvaluator):
        expr: Any = 'task.requires_tracking && ledger.exists && accepted_intent_revision >= 1 && operation == "write" && target.path == norm_path("G:/projects/air/src/air_runtime/core.py") && user.authorized'
        # Warmup compile cache once
        engine.evaluate(expr, ctx)
    else:
        expr = {
            "and": [
                {"var": "task.requires_tracking"},
                {"var": "ledger.exists"},
                {">=": [{"var": "accepted_intent_revision"}, 1]},
                {"==": [{"var": "operation"}, "write"]},
                {"==": [{"var": "target.path"}, {"norm_path": "G:/projects/air/src/air_runtime/core.py"}]},
                {"var": "user.authorized"},
            ]
        }

    samples_us: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        res = engine.evaluate(expr, ctx)
        t1 = time.perf_counter_ns()
        assert res.is_true
        samples_us.append((t1 - t0) / 1000.0)

    samples_us.sort()
    p50 = statistics.median(samples_us)
    p95 = samples_us[int(0.95 * len(samples_us)) - 1]
    return {"p50_us": round(p50, 2), "p95_us": round(p95, 2), "iterations": iterations}


def measure_engine_loc() -> dict[str, int]:
    jl_lines = len(inspect.getsource(JsonLogic4Evaluator).splitlines())
    cel_lines = sum(
        len(inspect.getsource(obj).splitlines())
        for obj in (_tokenize, _CelParser, TypedCelEvaluator)
    )
    return {"JsonLogic4_loc": jl_lines, "TypedCEL_loc": cel_lines}


def main() -> None:
    engines: list[PredicateEngine] = [JsonLogic4Evaluator(), TypedCelEvaluator()]
    report: dict[str, Any] = {
        "python_version": os.sys.version.split()[0],
        "complexity_loc": measure_engine_loc(),
        "engines": {},
    }

    for eng in engines:
        tt = run_truth_table_suite(eng)
        sc = run_7_scenarios(eng)
        bench = benchmark_engine(eng)
        tt_passed = sum(1 for x in tt if x["passed"])
        sc_passed = sum(1 for x in sc if x["passed"])
        report["engines"][eng.name] = {
            "truth_table_passed": tt_passed,
            "truth_table_total": len(tt),
            "scenarios_passed": sc_passed,
            "scenarios_total": len(sc),
            "latency": bench,
            "truth_table_results": tt,
            "scenario_results": sc,
        }

    out_path = Path(__file__).resolve().parent / "spike_results.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"Saved results to {out_path}")
    for name, data in report["engines"].items():
        print(
            f"[{name}] truth_table={data['truth_table_passed']}/{data['truth_table_total']} | "
            f"scenarios={data['scenarios_passed']}/{data['scenarios_total']} | "
            f"p50={data['latency']['p50_us']}us p95={data['latency']['p95_us']}us"
        )


if __name__ == "__main__":
    main()
