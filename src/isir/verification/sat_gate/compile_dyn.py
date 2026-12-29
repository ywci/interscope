# src/isir/verification/sat_gate/compile_dyn.py
#
# Dynamic obligation compiler: lower an ITP-side predicate (the `always`
# operand) into a bit-blasted formula. Backend-agnostic w.r.t. the model
# encoding path, but it drives the shared bit-blaster.

from typing import Tuple, Dict, List, Optional, Sequence, Union
from isir.utils.expr import parse_sexpr
from isir.verification.sat_gate.bitblast import BitBlaster


def const_vector(value: int, width: int, blaster: BitBlaster) -> List[int]:
    """Return an LSB-first var list for a constant value."""
    return [
        blaster.const_true() if (value >> i) & 1 else blaster.const_false()
        for i in range(width)
    ]

def _resize(bits: List[int], w: int, blaster: BitBlaster) -> List[int]:
    """Zero-extend (or truncate) a LSB-first bit list to width ``w``."""
    if len(bits) == w:
        return bits
    if len(bits) > w:
        return bits[:w]
    return bits + [blaster.const_false()] * (w - len(bits))



def bound_width(term, widths: Dict[str, int]) -> int:
    if isinstance(term, str):
        term = parse_sexpr(term)
    if isinstance(term, bool):
        return 1
    if isinstance(term, int):
        return max(1, term.bit_length())
    if isinstance(term, str):
        return widths.get(term, 1)
    if not isinstance(term, list) or not term:
        return 1
    op, args = term[0], term[1:]
    try:
        if op == "read":
            return widths.get(args[0], 1)
        if op == "const":
            return max(1, int(args[0]).bit_length())
        if op == "slice":
            return int(args[2]) - int(args[3]) + 1
        if op == "concat":
            return bound_width(args[0], widths) + bound_width(args[1], widths)
        if op == "ite":
            return max(bound_width(args[1], widths), bound_width(args[2], widths))
        if op == "add":
            return 1 + max(bound_width(args[0], widths), bound_width(args[1], widths))
        if op == "mul":
            return bound_width(args[0], widths) + bound_width(args[1], widths)
        if op in ("sub", "and", "or", "xor", "min", "max", "div", "mod", "rem"):
            return max(bound_width(args[0], widths), bound_width(args[1], widths))
        if op in ("not", "shl", "shr", "ashr", "rshift", "lshift"):
            return bound_width(args[0], widths)
        if op in ("eq", "neq", "le", "lte", "ge", "gte", "lt", "gt"):
            return 1
    except (IndexError, TypeError, ValueError):
        return 1
    return 1


def struct_width(term, widths: Dict[str, int]) -> int:
    """Structural (max-operand) width of a term (like smt_encode._term_width)."""
    if isinstance(term, str):
        term = parse_sexpr(term)
    if isinstance(term, bool):
        return 1
    if isinstance(term, int):
        return max(1, term.bit_length())
    if isinstance(term, str):
        return widths.get(term, 1)
    if not isinstance(term, list) or not term:
        return 1
    op, args = term[0], term[1:]
    try:
        if op == "read":
            return widths.get(args[0], 1)
        if op == "const":
            return int(args[1])
        if op == "slice":
            return int(args[2]) - int(args[3]) + 1
        if op == "concat":
            return struct_width(args[0], widths) + struct_width(args[1], widths)
        if op == "ite":
            return max(struct_width(args[1], widths), struct_width(args[2], widths))
        if op in ("add", "sub", "and", "or", "xor", "mul", "div", "mod", "rem",
                  "min", "max"):
            return max(struct_width(args[0], widths), struct_width(args[1], widths))
        if op in ("not", "shl", "shr", "ashr", "rshift", "lshift"):
            return struct_width(args[0], widths)
        if op in ("eq", "neq", "le", "lte", "ge", "gte", "lt", "gt"):
            return 1
    except (IndexError, TypeError, ValueError):
        return 1
    return 1




def _lower_term_uncached(term: Union[str, int, List], blaster: BitBlaster,
               widths: Dict[str, int], width: Optional[int] = None,
               name_map: Optional[Dict[str, str]] = None) -> List[int]:
    """Lower a term S-expression to an LSB-first var list.

    ``name_map`` remaps ``(read <name>)`` to an interned name (used for the
    primed next-state copy).
    """
    if isinstance(term, str):
        term = parse_sexpr(term)
    if isinstance(term, bool):
        return [blaster.const_true() if term else blaster.const_false()]
    if isinstance(term, int):
        w = width or max(1, term.bit_length())
        return const_vector(term, w, blaster)
    if isinstance(term, str):
        # a bare signal atom (e.g. the `inc` in a rule condition)
        raw = term
        name = name_map.get(raw, raw) if name_map else raw
        if raw in widths:
            w = widths[raw]
            return [blaster.symbols.intern(name, w) + i for i in range(w)]
        raise ValueError(f"unknown signal or term: {raw!r}")
    if not isinstance(term, list) or not term:
        raise ValueError(f"malformed term: {term!r}")

    op = term[0]
    args = term[1:]

    if op == "read":
        raw = args[0]
        name = name_map.get(raw, raw) if name_map else raw
        w = widths[raw]
        return [blaster.symbols.intern(name, w) + i for i in range(w)]
    if op == "const":
        value, w = args[0], args[1]
        return const_vector(int(value), int(w), blaster)
    if op == "slice":
        # (slice term hi lo) -> bits [lo..hi] (LSB-first).
        a = lower_term(args[0], blaster, widths, name_map=name_map)
        hi, lo = int(args[1]), int(args[2])
        if lo < 0 or hi < lo or hi >= len(a):
            raise ValueError(f"slice out of bounds: {lo}..{hi} of width {len(a)}")
        return a[lo:hi + 1]
    if op == "concat":
        # (concat high low) -> LSB-first: low ++ high.
        hi = lower_term(args[0], blaster, widths, name_map=name_map)
        lo = lower_term(args[1], blaster, widths, name_map=name_map)
        return lo + hi
    if op in ("min", "max"):
        a = lower_term(args[0], blaster, widths, name_map=name_map)
        b = lower_term(args[1], blaster, widths, name_map=name_map)
        w = width or max(len(a), len(b))
        a = _resize(a, w, blaster)
        b = _resize(b, w, blaster)
        le = blaster.blast_ule(a, b)
        out = [blaster.cnf.new_var() for _ in range(w)]
        # min = ite(a<=b, a, b);  max = ite(a<=b, b, a)
        blaster.blast_ite(le, a if op == "min" else b,
                          b if op == "min" else a, out)
        return out
    if op in ("add", "sub"):
        if width is not None:
            # context width from a comparison: thread it into both operands so
            # nested add chains do not truncate
            a = lower_term(args[0], blaster, widths, width=width, name_map=name_map)
            b = lower_term(args[1], blaster, widths, width=width, name_map=name_map)
        else:
            a = lower_term(args[0], blaster, widths, name_map=name_map)
            b = lower_term(args[1], blaster, widths, name_map=name_map)
        w = max(width or 0, len(a), len(b))
        a = _resize(a, w, blaster)
        b = _resize(b, w, blaster)
        out = [blaster.cnf.new_var() for _ in range(w)]
        (blaster.blast_add if op == "add" else blaster.blast_sub)(a, b, out)
        return out
    if op == "ite":
        sel = lower_pred(args[0], blaster, widths, name_map=name_map)
        a = lower_term(args[1], blaster, widths, name_map=name_map)
        b = lower_term(args[2], blaster, widths, name_map=name_map)
        w = width or max(len(a), len(b))
        a = _resize(a, w, blaster)
        b = _resize(b, w, blaster)
        out = [blaster.cnf.new_var() for _ in range(w)]
        blaster.blast_ite(sel, a, b, out)
        return out
    if op in ("and", "or", "xor"):
        a = lower_term(args[0], blaster, widths, name_map=name_map)
        for nxt_arg in args[1:]:
            b = lower_term(nxt_arg, blaster, widths, name_map=name_map)
            w = width or max(len(a), len(b))
            a = _resize(a, w, blaster)
            b = _resize(b, w, blaster)
            out = [blaster.cnf.new_var() for _ in range(w)]
            blaster.blast_bitwise(op, a, b, out)
            a = out
        return a
    if op == "not":
        a = lower_term(args[0], blaster, widths, name_map=name_map)
        out = [blaster.cnf.new_var() for _ in a]
        blaster.blast_not(a, out)
        return out
    if op in ("eq", "neq", "le", "lte", "ge", "gte", "lt", "gt"):
        # comparisons used in term position (1-bit boolean result).
        # Normalise operand widths (blast_eq/blast_ult silently truncate the
        # wider operand otherwise -> unsound).
        a = lower_term(args[0], blaster, widths, name_map=name_map)
        b = lower_term(args[1], blaster, widths, name_map=name_map)
        w = max(len(a), len(b))
        a = _resize(a, w, blaster)
        b = _resize(b, w, blaster)
        if op == "eq":
            return [blaster.blast_eq(a, b)]
        if op == "neq":
            eq = blaster.blast_eq(a, b)
            out = blaster.cnf.new_var()
            blaster.gate_not(out, eq)
            return [out]
        if op in ("le", "lte"):
            return [blaster.blast_ule(a, b)]
        if op in ("ge", "gte"):
            return [blaster.blast_ule(b, a)]
        if op == "lt":
            return [blaster.blast_ult(a, b)]
        return [blaster.blast_ult(b, a)]
    if op == "mul":
        # Power-of-two multiply is a left shift: (mul x 2^k) == x << k.  Avoid
        # the full O(wa*wb) multiplier for the common (mul (slice ...) 16) style.
        for lhs, rhs in ((args[0], args[1]), (args[1], args[0])):
            if (isinstance(rhs, int) and rhs > 0
                    and (rhs & (rhs - 1)) == 0):
                k = rhs.bit_length() - 1
                x = lower_term(lhs, blaster, widths, name_map=name_map)
                # result width = len(x) + k + 1 (matches bound_width = wa + wb);
                # the top bit is always 0 since x < 2**len(x).  Use a distinct
                # false literal per zero bit so downstream fixes stay independent.
                return ([blaster.const_false() for _ in range(k)]
                        + x + [blaster.const_false()])
        # wide multiply: result width = wa + wb
        a = lower_term(args[0], blaster, widths, name_map=name_map)
        b = lower_term(args[1], blaster, widths, name_map=name_map)
        wa, wb = len(a), len(b)
        w = wa + wb
        z = blaster.const_false()
        a = a + [z] * (w - wa)
        b = b + [z] * (w - wb)
        acc = None
        for i in range(wb):
            if i >= w:
                break
            row = [z] * w
            for j in range(w):
                if i + j < w:
                    out = blaster.cnf.new_var()
                    blaster.gate_and(out, a[j], b[i])
                    row[i + j] = out
            if acc is None:
                acc = row
            else:
                nxt = [blaster.cnf.new_var() for _ in range(w)]
                blaster.blast_add(acc, row, nxt)
                acc = nxt
        return acc if acc is not None else [z]
    if op == "mod":
        # Only constant moduli are supported (power-of-two: take the low bits).
        a = lower_term(args[0], blaster, widths, name_map=name_map)
        if isinstance(args[1], int) and args[1] > 0 \
                and (args[1] & (args[1] - 1)) == 0:
            nb = max(1, args[1].bit_length() - 1)
            return a[:nb] if nb < len(a) else _resize(a, nb, blaster)
        raise ValueError(f"unsupported mod: non-power-of-two {args[1]!r}")
    raise ValueError(f"unsupported term op: {op}")


def _fold_pred(args: List, blaster: BitBlaster, widths: Dict[str, int],
                name_map, op: str) -> int:
    """Left-fold an n-ary ``and``/``or`` predicate (single arg is identity)."""
    assert args, "empty and/or"
    acc = lower_pred(args[0], blaster, widths, name_map=name_map)
    gate = blaster.gate_and if op == "and" else blaster.gate_or
    for arg in args[1:]:
        v = lower_pred(arg, blaster, widths, name_map=name_map)
        out = blaster.cnf.new_var()
        gate(out, acc, v)
        acc = out
    return acc


def lower_pred(pred: Union[str, bool, List], blaster: BitBlaster,
               widths: Dict[str, int],
               name_map: Optional[Dict[str, str]] = None) -> int:
    """Lower a predicate S-expression to a 1-bit var (memoized).

    Shares the predicate-level structure (and/or/implies/eq/... gates) across
    calls, like ``lower_term`` shares term-level subexpressions.  This matters
    for memory-cell transitions where the same rule condition is inlined per
    cell: without it the condition is re-gated for every cell.
    """
    global _LOWER_MEMO
    if _LOWER_MEMO is not None and name_map is None:
        key = None
        try:
            from isir.verification.sat_gate.function_inliner import sexpr_to_string
            key = ("pred", sexpr_to_string(pred) if not isinstance(pred, str)
                   else pred)
            hit = _LOWER_MEMO.get(key)
            if hit is not None:
                return hit
        except Exception:  # noqa: BLE001
            key = None
        out = _lower_pred_uncached(pred, blaster, widths, name_map=name_map)
        if key is not None:
            _LOWER_MEMO[key] = out
        return out
    return _lower_pred_uncached(pred, blaster, widths, name_map=name_map)


def _lower_pred_uncached(pred: Union[str, bool, List], blaster: BitBlaster,
                         widths: Dict[str, int],
                         name_map: Optional[Dict[str, str]] = None) -> int:
    """Lower a predicate S-expression to a 1-bit var."""
    if isinstance(pred, str):
        pred = parse_sexpr(pred)
    if isinstance(pred, bool):
        return blaster.const_true() if pred else blaster.const_false()
    if isinstance(pred, str):
        # a bare 1-bit signal atom used as a predicate
        raw = pred
        name = name_map.get(raw, raw) if name_map else raw
        if raw in widths and widths[raw] == 1:
            return blaster.symbols.intern(name, 1)
        raise ValueError(f"unsupported bare signal predicate: {raw!r}")
    if not isinstance(pred, list) or not pred:
        raise ValueError(f"malformed predicate: {pred!r}")

    op = pred[0]
    args = pred[1:]

    if op == "read":
        # a signal used directly as a predicate: 1-bit is the var; multi-bit is
        # the OR-reduction (nonzero).
        raw = args[0]
        name = name_map.get(raw, raw) if name_map else raw
        w = widths[raw]
        if w == 1:
            return blaster.symbols.intern(name, 1)
        acc = blaster.symbols.intern(name, w)  # first bit
        for i in range(1, w):
            out = blaster.cnf.new_var()
            blaster.gate_or(out, acc, blaster.symbols.intern(name, w) + i)
            acc = out
        return acc
    if op == "and":
        return _fold_pred(args, blaster, widths, name_map, "and")
    if op == "or":
        return _fold_pred(args, blaster, widths, name_map, "or")
    if op == "not":
        a = lower_pred(args[0], blaster, widths, name_map=name_map)
        out = blaster.cnf.new_var()
        blaster.gate_not(out, a)
        return out
    if op == "implies":
        # (implies a b) = (or (not a) b)
        a = lower_pred(args[0], blaster, widths, name_map=name_map)
        b = lower_pred(args[1], blaster, widths, name_map=name_map)
        na = blaster.cnf.new_var()
        blaster.gate_not(na, a)
        out = blaster.cnf.new_var()
        blaster.gate_or(out, na, b)
        return out
    if op in ("eq", "neq"):
        # Decompose (add (mul X 2^k) C) equalities: since C < 2^k, the wide
        # add is just X in the high bits and C in the low k bits, so
        #   (= (add (mul X1 2^k) C1) (add (mul X2 2^k) C2))  =  (= X1 X2) ∧ (= C1 C2)
        #   (= (add (mul X  2^k) C ) Y)                       =  (= X (slice Y hi k)) ∧ (= C (slice Y k-1 0))
        if op == "eq":
            def _am(e):
                if not (isinstance(e, list) and len(e) == 3
                        and e[0] == "add"):
                    return None
                for _t, _c in ((e[1], e[2]), (e[2], e[1])):
                    if (isinstance(_t, list) and _t and _t[0] == "mul"
                            and isinstance(_t[2], int) and _t[2] > 0
                            and (_t[2] & (_t[2] - 1)) == 0
                            and isinstance(_c, int) and 0 <= _c < _t[2]):
                        return (_t[1], _t[2].bit_length() - 1, _c)
                return None
            _a0 = _am(args[0])
            _a1 = _am(args[1])
            if _a0 is not None and _a1 is not None and _a0[1] == _a1[1]:
                return lower_pred(
                    ["and", ["eq", _a0[0], _a1[0]], ["eq", _a0[2], _a1[2]]],
                    blaster, widths, name_map=name_map)
            for _lhs, _rhs in ((args[0], args[1]), (args[1], args[0])):
                _a = _am(_lhs)
                if _a is not None:
                    _X, _k, _C = _a
                    _wY = struct_width(_rhs, widths)
                    if _wY > _k:
                        return lower_pred(
                            ["and",
                             ["eq", _X, ["slice", _rhs, _wY - 1, _k]],
                             ["eq", _C, ["slice", _rhs, _k - 1, 0]]],
                            blaster, widths, name_map=name_map)
        _wc = max(struct_width(args[0], widths), struct_width(args[1], widths))
        a = lower_term(args[0], blaster, widths, width=_wc, name_map=name_map)
        b = lower_term(args[1], blaster, widths, width=_wc, name_map=name_map)
        w = max(len(a), len(b))
        a = _resize(a, w, blaster)
        b = _resize(b, w, blaster)
        eq = blaster.blast_eq(a, b)
        if op == "eq":
            return eq
        out = blaster.cnf.new_var()
        blaster.gate_not(out, eq)
        return out
    if op in ("le", "lte", "ge", "gte", "lt", "gt"):
        _wc = max(struct_width(args[0], widths), struct_width(args[1], widths))
        a = lower_term(args[0], blaster, widths, width=_wc, name_map=name_map)
        b = lower_term(args[1], blaster, widths, width=_wc, name_map=name_map)
        w = max(len(a), len(b))
        a = _resize(a, w, blaster)
        b = _resize(b, w, blaster)
        if op in ("le", "lte"):
            return blaster.blast_ule(a, b)
        if op in ("ge", "gte"):
            return blaster.blast_ule(b, a)
        if op == "lt":
            return blaster.blast_ult(a, b)
        return blaster.blast_ult(b, a)
    raise ValueError(f"unsupported predicate op: {op}")


def compile_base_entail(init_values: Dict[str, int], inv_pred: Union[str, List],
                        widths: Dict[str, int]) -> BitBlaster:
    """Compile ``Init ∧ ¬Inv`` (BASE_ENTAIL) to a BitBlaster with unit clauses
    fixing the initial values and a negation unit on the invariant."""
    blaster = BitBlaster()
    # intern the init signal vars + fix them
    for name, val in init_values.items():
        w = widths[name]
        base = blaster.symbols.intern(name, w)
        for i in range(w):
            blaster.add_clause([base + i if (val >> i) & 1 else -(base + i)])
    inv = lower_pred(inv_pred, blaster, widths)
    blaster.add_clause([-inv])  # ¬Inv
    return blaster


def compile_transitions(transitions: Dict[str, Union[str, List]],
                        widths: Dict[str, int]) -> "Tuple[BitBlaster, Dict[str, str]]":
    """Compile the transition relation T(s,s') alone — the shareable fragment
    for incremental reuse across properties with the same COI slice.

    Returns ``(blaster, primed_map)`` where ``primed_map`` maps each signal to
    its primed name (interned in the blaster's symbol table).
    """
    global _LOWER_MEMO
    blaster = BitBlaster()
    primed_map: Dict[str, str] = {}
    _prev_memo = _LOWER_MEMO
    _LOWER_MEMO = {} if _USE_MEMO else None
    try:
        for name, next_expr in transitions.items():
            w = widths[name]
            nxt = lower_term(next_expr, blaster, widths)
            # The lowered next-state term can be 1 bit wider than the declared
            # signal (e.g. an 8-bit counter written from a 9-bit add/sub); the
            # register assignment is modulo 2^w -> resize (truncate) to w.
            nxt = _resize(nxt, w, blaster)
            pname = name + "'"
            primed = [blaster.symbols.intern(pname, w) + i for i in range(w)]
            eq = blaster.blast_eq(primed, nxt)
            blaster.add_clause([eq])  # primed == nxt
            primed_map[name] = pname
    finally:
        _LOWER_MEMO = _prev_memo
    return blaster, primed_map


def ind_step_from_t(t_blaster: BitBlaster, inv_pred: Union[str, List],
                    widths: Dict[str, int],
                    primed_map: Dict[str, str]) -> BitBlaster:
    """Add ``Inv(s) ∧ ¬Inv(s')`` to a T-only blaster (a fresh COPY of a cached
    T fragment), completing the IND_STEP formula."""
    inv = lower_pred(inv_pred, t_blaster, widths)
    t_blaster.add_clause([inv])
    inv_prime = lower_pred(inv_pred, t_blaster, widths, name_map=primed_map)
    t_blaster.add_clause([-inv_prime])
    return t_blaster


def compile_ind_step(inv_pred: Union[str, List],
                     transitions: Dict[str, Union[str, List]],
                     widths: Dict[str, int]) -> BitBlaster:
    """Compile ``Inv(s) ∧ T(s,s') ∧ ¬Inv(s')`` (IND_STEP).

    ``transitions`` maps each state signal to its next-state S-expression over
    the current state (e.g. ``{"count": "(add (read count) 1)"}``).
    """
    blaster, primed_map = compile_transitions(transitions, widths)
    return ind_step_from_t(blaster, inv_pred, widths, primed_map)


def compile_bad_cube_step_with_selectors(
        local_blocks: Sequence[Union[str, List]],
        transitions: Dict[str, Union[str, List]],
        widths: Dict[str, int],
        cube) -> "tuple[BitBlaster, Dict[tuple, int]]":
    """Compile ``BAD_CUBE_STEP(F, cube)`` with a selector literal per cube literal.

    For each cube literal ``(name, value)`` a fresh selector ``a_l`` is attached
    to BOTH the antecedent (``a_l → ¬l(s)``) and the consequent (``a_l → l(s')``).
    Solving under the assumptions ``{a_l}`` and reading the failed core lets the
    caller drop every literal whose selector is unused by the refutation.
    """
    blaster = BitBlaster()
    for block in local_blocks:
        blaster.add_clause([lower_pred(block, blaster, widths)])

    # Antecedent ¬b(s) = ∨_l ¬l(s) is a SINGLE clause; the selector gates each
    # ¬l(s) via a_l → ¬l(s) = (¬a_l ∨ ¬l(s)).  Under {a_l} the clause is the
    # plain ∨ ¬l(s); with a_l unassigned the solver can drop the disjunct.
    selectors: Dict[tuple, int] = {}
    antecedent: List[int] = []
    for name, value in sorted(cube):
        sel = blaster.cnf.new_var()
        selectors[(name, value)] = sel
        lit_cur = lower_pred(["eq", ["read", name], value], blaster, widths)
        antecedent.extend([-sel, -lit_cur])   # ¬a_l ∨ ¬l(s)
    blaster.add_clause(antecedent)

    primed_map: Dict[str, str] = {}
    for name, next_expr in transitions.items():
        w = widths[name]
        nxt = lower_term(next_expr, blaster, widths)
        pname = name + "'"
        primed = [blaster.symbols.intern(pname, w) + i for i in range(w)]
        eq = blaster.blast_eq(primed, nxt)
        blaster.add_clause([eq])
        primed_map[name] = pname

    for name, value in sorted(cube):
        sel = selectors[(name, value)]
        lit_next = lower_pred(["eq", ["read", name], value], blaster, widths,
                              name_map=primed_map)
        blaster.add_clause([-sel, lit_next])  # a_l -> l(s')

    return blaster, selectors


_LOWER_MEMO = None
_USE_MEMO = True


def lower_term(term: Union[str, int, List], blaster: BitBlaster,
               widths: Dict[str, int], width: Optional[int] = None,
               name_map: Optional[Dict[str, str]] = None) -> List[int]:
    global _LOWER_MEMO
    if _LOWER_MEMO is not None and name_map is None:
        key = None
        try:
            from isir.verification.sat_gate.function_inliner import sexpr_to_string
            key = (sexpr_to_string(term) if not isinstance(term, str) else term,
                   width)
            hit = _LOWER_MEMO.get(key)
            if hit is not None:
                return hit
        except Exception:  # noqa: BLE001
            key = None
        out = _lower_term_uncached(term, blaster, widths, width=width,
                                   name_map=name_map)
        if key is not None:
            _LOWER_MEMO[key] = out
        return out
    return _lower_term_uncached(term, blaster, widths, width=width,
                                name_map=name_map)
