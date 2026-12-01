# tests/unit/test_width_consistency.py
#
# Systematic width-consistency audit for BOTH encoders.
#
# SMT: every operator shape is rendered through `_term` and the result's
# actual width is verified by z3 itself — each render is asserted equal to a
# fresh constant declared at the width `_term_width` claims.  A mismatched
# sort anywhere shows up as a z3 `(error …)` in this audit before any
# user-facing spec can hit it.
#
# Kōika: the DSL render is text-audited for the `bits_t current_width`
# invariant — every literal, register read, and extcall must be (or be
# coerced to) the context width.

import re
import subprocess
import tempfile
from pathlib import Path

import pytest

from isir.utils.expr import parse_sexpr
from isir.verification.sat_gate.smt_encode import (
    _declare, _term, _term_width,
)

pytestmark = pytest.mark.skipif(not __import__("shutil").which("z3"),
                                reason="z3 not installed")

WIDTHS = {"a": 8, "b": 4, "c": 16, "x": 8, "y": 16}
ENV = {}
MEMORIES = {"m": (8, 8)}
FUNCTIONS = {"exp": ([16], 20), "rsqrt": ([32], 16)}

# (shape, op) pairs covering the full term surface.
SHAPES = {
    "read": ["read", "a"],
    "const": ["const", 300],
    "add": ["add", "a", "c"],
    "sub": ["sub", "a", "b"],
    "mul": ["mul", "a", "c"],
    "div": ["div", "a", "b"],
    "mod": ["mod", "a", "b"],
    "rem": ["rem", "a", "b"],
    "shl": ["shl", "a", "b"],
    "shr": ["shr", "a", "b"],
    "ashr": ["ashr", "c", "b"],
    "slice": ["slice", "c", 7, 0],
    "concat": ["concat", "a", "b"],
    "ite": ["ite", True, "a", "c"],
    "and": ["and", "a", "b"],
    "or": ["or", "a", "b"],
    "xor": ["xor", "a", "c"],
    "not": ["not", "a"],
    "mul_full": ["mul_full", "a", "b"],
    "clamp": ["clamp", "min", "a", "c"],
    "mem_read": ["mem_read", "m", ["add", "a", "b"]],
    "uf_wide_arg": ["exp", ["add", "a", "c"]],
    "uf_narrow_arg": ["rsqrt", "a"],
}


def _build_audit_query():
    decls = _declare(ENV, WIDTHS, memories=MEMORIES, functions=FUNCTIONS)
    asserts = []
    for i, (name, shape) in enumerate(SHAPES.items()):
        expr = parse_sexpr(shape) if isinstance(shape, str) else shape
        rendered = _term(expr, WIDTHS, ENV, memories=MEMORIES, functions=FUNCTIONS)
        w = _term_width(expr, WIDTHS, MEMORIES, functions=FUNCTIONS)
        assert w >= 1, f"{name}: width inference failed"
        decls.append(f"(declare-const r{i} (_ BitVec {w}))")
        asserts.append(f"(assert (= r{i} {rendered}))")
    return "(set-logic QF_AUFBV)\n" + "\n".join(decls) + "\n".join(asserts) + "\n(check-sat)\n"


def test_smt_renders_are_width_consistent():
    """z3 accepts every rendered term at the width `_term_width` claims."""
    body = _build_audit_query()
    with tempfile.NamedTemporaryFile("w", suffix=".smt2", delete=False) as f:
        f.write(body)
        path = Path(f.name)
    try:
        out = subprocess.run(["z3", str(path)], capture_output=True, text=True,
                             timeout=120).stdout
    finally:
        path.unlink()
    assert "(error" not in out, f"width mismatch in the audit query:\n{out[:2000]}\n{body[:2000]}"


def test_koika_renders_are_context_width():
    """Every Kōika DSL render is `bits_t current_width`-typed by construction."""
    from isir.lowering.koika_to_rtl import _coq_bits_expr, _reg_ctor
    widths = {_reg_ctor("x"): 8, _reg_ctor("y"): 16}
    shapes = {
        "read_same": (["read", "x"], 8),
        "read_narrow": (["read", "x"], 16),
        "add": (["add", ["read", "x"], 131072], 16),
        "sub": (["sub", "y", "x"], 16),
        "bitwise": (["xor", ["read", "x"], "y"], 16),
        "not": (["not", ["read", "x"]], 8),
        "ite": (["ite", True, ["read", "x"], ["read", "y"]], 16),
        "min": (["min", ["read", "x"], "y"], 16),
        "literal": (300, 16),
    }
    for name, (shape, w) in shapes.items():
        out = _coq_bits_expr(parse_sexpr(shape) if isinstance(shape, (list, str)) else shape,
                             widths, w)
        # literals must carry the context width (the DSL `if` condition is
        # legitimately 1-bit, so strip those first)
        stripped = re.sub(r"\(if \|\d+`d[01]\| ", "(if ", out)
        for m in re.finditer(r"\|(\d+)`d", stripped):
            assert int(m.group(1)) == w, f"{name}: literal at wrong width: {out}"
        # register reads must be bare (same width) or zero-extended to w
        for m in re.finditer(r"read0\(([^)]*)\)", out):
            reg = m.group(1)
            rw = widths.get(reg, 32)
            if rw == w:
                assert f"zeroExtend(read0({reg})" not in out, f"{name}: unnecessary extend"
            else:
                assert f"zeroExtend(read0({reg}), {w})" in out, \
                    f"{name}: read of {reg} ({rw}b) not coerced to {w}b: {out}"
