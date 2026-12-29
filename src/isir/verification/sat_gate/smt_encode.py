# src/isir/verification/sat_gate/smt_encode.py
#
# Independent second encoder: lower a predicate to SMT-LIB QF_BV and solve via
# the z3 binary. This is a DIFFERENT encoding route from the bit-blaster, so
# dual-encoder agreement can catch cross-route divergence.

import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from isir.utils.logger import get_logger

logger = get_logger(__name__)

_Z3_SESSIONS: Dict[str, object] = {}
_Z3_LOCK = None


def _z3_run_body(body: str, timeout: int = 60) -> Optional[str]:
    """Run a self-contained SMT-LIB body (starting with set-logic) via the
    pooled z3 session.  Returns the solver output text, or None to signal
    the caller to use its subprocess fallback."""
    global _Z3_LOCK
    if timeout <= 0:
        return None
    try:
        import threading
        if _Z3_LOCK is None:
            _Z3_LOCK = threading.Lock()
        from isir.verification.sat_gate.smt_incremental import SmtSession
        logic = "QF_ABV"
        rest = body
        if body.startswith("(set-logic "):
            nl = body.find("\n")
            logic = body[len("(set-logic "):nl].strip().rstrip(")").strip()
            rest = body[nl + 1:]
        with _Z3_LOCK:
            sess = _Z3_SESSIONS.get(logic)
            if sess is None:
                sess = SmtSession([], logic=logic, timeout=timeout)
                _Z3_SESSIONS[logic] = sess
            sess.timeout = timeout
            out = sess._roundtrip(rest)
            if "__IS_DONE__" not in out:
                # timeout or desync: drop the session, fall back to subprocess
                try:
                    sess.close()
                except Exception:
                    pass
                _Z3_SESSIONS.pop(logic, None)
                return None
        return out.split("__IS_DONE__", 1)[0]
    except Exception:
        try:
            _Z3_SESSIONS.clear()
        except Exception:
            pass
        return None


def _dump_failed_model_query(body: str) -> Optional[str]:
    """Persist a failed CTI model query for offline diagnosis."""
    try:
        from isir.utils.config_loader import get_project_root
        out_dir = get_project_root() / "build" / "debug_smt"
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / f"cti_model_{int(time.time())}.smt2"
        dest.write_text(body)
        return str(dest)
    except Exception:
        return None
from isir.utils.expr import parse_sexpr


def _term_width(term, widths: Dict[str, int],
                memories: Optional[Dict[str, "tuple[int, int]"]] = None,
                functions: Optional[Dict[str, "tuple[list, int]"]] = None) -> int:
    """Return the bit width of a term S-expression."""
    if isinstance(term, str):
        term = parse_sexpr(term)
        if isinstance(term, str):
            # a bare signal atom
            if term in widths:
                return widths[term]
            if term.startswith("__primed_"):
                # two-state transition operands mark the primed state's
                # reads; resolve their width from the underlying name.
                base = term[len("__primed_"):]
                if base in widths:
                    return widths[base]
            if memories and term in memories:
                return memories[term][0]
            return 1
    if isinstance(term, int):
        return max(1, term.bit_length())
    if isinstance(term, list) and term:
        op = term[0]
        if op == "read":
            return widths[term[1]]
        if op == "mem_read" and memories and term[1] in memories:
            return memories[term[1]][0]
        if op == "mem_write":
            base = _mem_base_name(term[1])
            if isinstance(base, str) and memories and base in memories:
                return memories[base][0]
        if op == "slice":
            # structure: ['slice', term, hi, lo]
            return int(term[2]) - int(term[3]) + 1
        if op == "concat":
            return _term_width(term[1], widths, memories, functions=functions) + _term_width(term[2], widths, memories, functions=functions)
        if op == "const":
            return max(1, int(term[1]).bit_length())
        if op == "ite":
            return max(_term_width(term[2], widths, memories, functions=functions),
                       _term_width(term[3], widths, memories, functions=functions))
        if op == "clamp":
            # structure: ['clamp', mode, a, b]
            return min(_term_width(term[2], widths, memories, functions=functions),
                       _term_width(term[3], widths, memories, functions=functions))
        if op == "mul_full":
            return _term_width(term[1], widths, memories, functions=functions) + _term_width(term[2], widths, memories, functions=functions)
        if op == "mul":
            # multiplication grows: width = wa + wb (like mul_full).  A
            # max-width mul overflows address computations such as
            # (mul (slice x hi lo) K).
            return (_term_width(term[1], widths, memories, functions=functions)
                    + _term_width(term[2], widths, memories, functions=functions))
        if op in ("add", "sub", "and", "or", "xor", "div", "mod", "rem",
                  "min", "max"):
            return max(_term_width(term[1], widths, memories, functions=functions),
                       _term_width(term[2], widths, memories, functions=functions))
        if op == "not":
            return _term_width(term[1], widths, memories, functions=functions)
        if op in ("shl", "shr", "ashr", "rshift", "lshift"):
            return max(_term_width(term[1], widths, memories, functions=functions),
                       _term_width(term[2], widths, memories, functions=functions))
        if functions and op in functions:
            return functions[op][1]
    return 1


def _bound_width(term, widths: Dict[str, int],
                 memories=None, functions=None) -> int:
    if isinstance(term, str):
        term = parse_sexpr(term)
    if isinstance(term, bool):
        return 1
    if isinstance(term, int):
        return max(1, term.bit_length())
    if isinstance(term, str):
        if term in widths:
            return widths[term]
        if memories and term in memories:
            return memories[term][0]
        return 1
    if not isinstance(term, list) or not term:
        return 1
    op, args = term[0], term[1:]
    try:
        if op == "read":
            return widths.get(args[0], 1)
        if op == "mem_read" and memories and args[0] in memories:
            return memories[args[0]][0]
        if op == "const":
            return max(1, int(args[0]).bit_length())
        if op == "slice":
            return int(args[2]) - int(args[3]) + 1
        if op == "concat":
            return (_bound_width(args[0], widths, memories, functions)
                    + _bound_width(args[1], widths, memories, functions))
        if op == "ite":
            return max(_bound_width(args[1], widths, memories, functions),
                       _bound_width(args[2], widths, memories, functions))
        if op == "add":
            return 1 + max(_bound_width(args[0], widths, memories, functions),
                           _bound_width(args[1], widths, memories, functions))
        if op == "mul":
            return (_bound_width(args[0], widths, memories, functions)
                    + _bound_width(args[1], widths, memories, functions))
        if op in ("sub", "and", "or", "xor", "min", "max", "div", "mod", "rem"):
            return max(_bound_width(args[0], widths, memories, functions),
                       _bound_width(args[1], widths, memories, functions))
        if op in ("not", "shl", "shr", "ashr", "rshift", "lshift"):
            return _bound_width(args[0], widths, memories, functions)
        if op in ("eq", "neq", "le", "ge", "lt", "gt", "gte", "lte"):
            return 1
        if functions and op in functions:
            return functions[op][1]
    except (IndexError, TypeError, ValueError):
        return 1
    return 1


def _mem_base_name(term):
    """Base memory name of a (possibly nested) mem_write/store/ite/read chain."""
    while isinstance(term, list) and term and term[0] in ("mem_write", "ite", "read"):
        if term[0] == "mem_write":
            term = term[1]
        elif term[0] == "read":
            term = term[1]
        else:
            # (ite cond then else): both branches are arrays of the same
            # memory; follow the else branch (the accumulated result).
            term = term[3] if len(term) > 3 else term[2]
    return term


def _is_memory_term(term, memories) -> bool:
    """True if the term is a memory (array) reference."""
    if not memories:
        return False
    if isinstance(term, str):
        term = parse_sexpr(term)
    if isinstance(term, list) and term:
        op = term[0]
        if op == "read" and term[1] in memories:
            return True
        if op in ("mem_read", "mem_write"):
            base = _mem_base_name(term[1])
            if isinstance(base, str) and base in memories:
                return True
    return False


def _term(term, widths: Dict[str, int], env: Dict[str, str],
          width: Optional[int] = None,
          memories: Optional[Dict[str, "tuple[int, int]"]] = None,
          functions: Optional[Dict[str, "tuple[list, int]"]] = None) -> str:
    """S-expression term -> SMT-LIB QF_ABV expression string."""
    if isinstance(term, str):
        term = parse_sexpr(term)
    if isinstance(term, bool):
        # a boolean literal in term position is a 1-bit constant.
        return "#b1" if term else "#b0"
    if isinstance(term, int):
        w = width or max(1, term.bit_length())
        return f"(_ bv{term} {w})"
    if isinstance(term, str):
        if term in env:
            return env[term]
        if term in widths:
            return env[term]
        if memories and term in memories:
            return env[term]
        raise ValueError(f"unknown signal {term!r}")
    if not isinstance(term, list):
        raise ValueError(f"malformed term {term!r}")

    op, args = term[0], term[1:]
    if op in ("read", "prev"):
        return env[args[0]]
    if op == "mem_read":
        mem = args[0]
        _elem_w, addr_w = memories[mem]
        idx = _term(args[1], widths, env, memories=memories, functions=functions)
        idx = _coerce(idx, _term_width(args[1], widths, memories, functions=functions), addr_w)
        _depth = getattr(memories[mem], "depth", None)
        if _depth and int(_depth) < (1 << addr_w):
            return (f"(ite (bvult {idx} (_ bv{int(_depth)} {addr_w})) "
                    f"(select {env[mem]} {idx}) (_ bv0 {_elem_w}))")
        return f"(select {env[mem]} {idx})"
    if op == "mem_write":
        mem_arg = args[0]
        mem = _mem_base_name(mem_arg)
        elem_w, addr_w = memories[mem]
        if isinstance(mem_arg, str):
            base_arr = env[mem]
        else:
            # nested store chain: store(store(m, i1, v1), i2, v2)
            base_arr = _term(mem_arg, widths, env, memories=memories,
                             functions=functions)
        idx = _term(args[1], widths, env, memories=memories, functions=functions)
        idx = _coerce(idx, _term_width(args[1], widths, memories, functions=functions), addr_w)
        val = _term(args[2], widths, env, width=elem_w,
                    memories=memories, functions=functions)
        if not isinstance(args[2], int):
            # Integer literals are already sized at `elem_w` by the `width=`
            # parameter above; composite values must wrap to the element width.
            val = _coerce(val, _term_width(args[2], widths, memories, functions=functions), elem_w)
        _depth = getattr(memories[mem], "depth", None)
        if _depth and int(_depth) < (1 << addr_w):
            return (f"(ite (bvult {idx} (_ bv{int(_depth)} {addr_w})) "
                    f"(store {base_arr} {idx} {val}) {base_arr})")
        return f"(store {base_arr} {idx} {val})"
    if op == "slice":
        aw = _term_width(args[0], widths, memories, functions=functions)
        hi, lo = int(args[1]), int(args[2])
        if lo < 0 or hi < lo or hi >= aw:
            raise ValueError(f"slice out of bounds: {lo}..{hi} of width {aw}")
        a = _term(args[0], widths, env, memories=memories, functions=functions)
        return f"((_ extract {hi} {lo}) {a})"
    if op == "concat":
        a = _term(args[0], widths, env, memories=memories, functions=functions)
        b = _term(args[1], widths, env, memories=memories, functions=functions)
        return f"(concat {a} {b})"
    if op in ("shl", "shr", "ashr", "rshift", "lshift"):
        a = _term(args[0], widths, env, memories=memories, functions=functions)
        aw = _term_width(args[0], widths, memories, functions=functions)
        n = _term(args[1], widths, env, memories=memories, functions=functions)
        nw = _term_width(args[1], widths, memories, functions=functions)
        # Result width is max(operand widths) (the evaluator wraps by op_w), so
        # widen whichever side is narrower (e.g. `(shl 1 rb)` at 32 bits).
        w = max(aw, nw)
        if aw < w:
            a = f"((_ zero_extend {w - aw}) {a})"
        if nw < w:
            n = f"((_ zero_extend {w - nw}) {n})"
        f = {"shl": "bvshl", "lshift": "bvshl",
             "shr": "bvlshr", "rshift": "bvlshr",
             "ashr": "bvashr"}[op]
        return f"({f} {a} {n})"
    if op == "clamp":
        # min/max clamp: result width is the NARROWER operand (the clamp bound).
        mode, a, b = args[0], args[1], args[2]
        wa, wb = _term_width(a, widths, memories, functions=functions), _term_width(b, widths, memories, functions=functions)
        w = min(wa, wb)
        at = _term(a, widths, env, memories=memories, functions=functions)
        bt = _term(b, widths, env, memories=memories, functions=functions)
        if wa > w:
            at = f"((_ extract {w - 1} 0) {at})"
        elif wa < w:
            at = f"((_ zero_extend {w - wa}) {at})"
        if wb > w:
            bt = f"((_ extract {w - 1} 0) {bt})"
        elif wb < w:
            bt = f"((_ zero_extend {w - wb}) {bt})"
        f = "bvule" if mode == "min" else "bvuge"
        return f"(ite ({f} {at} {bt}) {at} {bt})"

    # Uninterpreted function call (declared blackbox): UF over bit-vectors.
    if functions and op in functions:
        param_ws, _ret_w = functions[op]
        rendered = []
        for a, pw in zip(args, param_ws):
            ra = _term(a, widths, env, memories=memories, functions=functions)
            aw = _term_width(a, widths, memories, functions=functions)
            ra = _coerce(ra, aw, pw)
            rendered.append(ra)
        return f"(f_{op} {' '.join(rendered)})"

    if op == "mul_full":
        # full-width multiply: zero-extend both operands to wa+wb bits.
        wa, wb = _term_width(args[0], widths, memories, functions=functions), _term_width(args[1], widths, memories, functions=functions)
        a = _term(args[0], widths, env, memories=memories, functions=functions)
        b = _term(args[1], widths, env, memories=memories, functions=functions)
        return f"(bvmul ((_ zero_extend {wb}) {a}) ((_ zero_extend {wa}) {b}))"
    if op in ("min", "max"):
        wa = _term_width(args[0], widths, memories, functions=functions)
        wb = _term_width(args[1], widths, memories, functions=functions)
        w = max(wa, wb)
        a = _term(args[0], widths, env, memories=memories, functions=functions)
        b = _term(args[1], widths, env, memories=memories, functions=functions)
        if wa < w:
            a = f"((_ zero_extend {w - wa}) {a})"
        if wb < w:
            b = f"((_ zero_extend {w - wb}) {b})"
        f = "bvule" if op == "min" else "bvuge"
        return f"(ite ({f} {a} {b}) {a} {b})"
    if op in ("mul", "div", "mod", "rem"):
        wa, wb = (_term_width(args[0], widths, memories, functions=functions),
                  _term_width(args[1], widths, memories, functions=functions))
        w = (wa + wb) if op == "mul" else max(wa, wb)
        a = _term(args[0], widths, env, memories=memories, functions=functions)
        b = _term(args[1], widths, env, memories=memories, functions=functions)
        if wa < w:
            a = f"((_ zero_extend {w - wa}) {a})"
        if wb < w:
            b = f"((_ zero_extend {w - wb}) {b})"
        f = {"mul": "bvmul", "div": "bvudiv", "mod": "bvurem", "rem": "bvurem"}[op]
        return f"({f} {a} {b})"
    if op in ("add", "sub", "and", "or", "xor"):
        # Masking: `and`/`or` with a narrower constant operand truncates the
        # wider operand to the constant's width (e.g. `(and x 255)` -> 8-bit),
        # then zero-extends the result back to the max operand width so the
        # emitted width matches `_term_width`.
        if op in ("and", "or") and isinstance(args[1], int):
            wc = _term_width(args[1], widths, memories, functions=functions)
            ww = _term_width(args[0], widths, memories, functions=functions)
            if wc < ww:
                a = _term(args[0], widths, env, memories=memories, functions=functions)
                b = _term(args[1], widths, env, memories=memories, functions=functions)
                a = f"((_ extract {wc - 1} 0) {a})"
                f = "bvand" if op == "and" else "bvor"
                return f"((_ zero_extend {ww - wc}) ({f} {a} {b}))"
        wa, wb = (_term_width(args[0], widths, memories, functions=functions),
                  _term_width(args[1], widths, memories, functions=functions))
        if op == "add" and width is not None:
            # context width from a comparison: thread it into the add chain
            # so nested adds (e.g. a popcount) do not truncate
            w = max(wa, wb, width)
            ai = isinstance(args[0], list) and args[0] and args[0][0] == "add"
            bi = isinstance(args[1], list) and args[1] and args[1][0] == "add"
            a = _term(args[0], widths, env, width=(width if ai else None),
                      memories=memories, functions=functions)
            b = _term(args[1], widths, env, width=(width if bi else None),
                      memories=memories, functions=functions)
            wae = width if ai else wa
            wbe = width if bi else wb
            if wae < w:
                a = f"((_ zero_extend {w - wae}) {a})"
            if wbe < w:
                b = f"((_ zero_extend {w - wbe}) {b})"
            return f"(bvadd {a} {b})"
        w = max(wa, wb)
        a = _term(args[0], widths, env, memories=memories, functions=functions)
        b = _term(args[1], widths, env, memories=memories, functions=functions)
        if wa < w:
            a = f"((_ zero_extend {w - wa}) {a})"
        if wb < w:
            b = f"((_ zero_extend {w - wb}) {b})"
        f = {"add": "bvadd", "sub": "bvsub", "and": "bvand", "or": "bvor", "xor": "bvxor"}[op]
        return f"({f} {a} {b})"
    if op == "not":
        a = _term(args[0], widths, env, memories=memories, functions=functions)
        return f"(bvnot {a})"
    if op == "const":
        v = int(args[0])
        w = width if width is not None else max(1, v.bit_length())
        return f"(_ bv{v} {w})"
    if op == "ite":
        s = _pred(args[0], widths, env, memories=memories, functions=functions)
        if _is_memory_term(args[1], memories) or _is_memory_term(args[2], memories):
            a = _term(args[1], widths, env, memories=memories, functions=functions)
            b = _term(args[2], widths, env, memories=memories, functions=functions)
            return f"(ite {s} {a} {b})"
        wa, wb = _term_width(args[1], widths, memories, functions=functions), _term_width(args[2], widths, memories, functions=functions)
        w = max(wa, wb)
        a = _term(args[1], widths, env, memories=memories, functions=functions)
        b = _term(args[2], widths, env, memories=memories, functions=functions)
        if wa < w:
            a = f"((_ zero_extend {w - wa}) {a})"
        if wb < w:
            b = f"((_ zero_extend {w - wb}) {b})"
        return f"(ite {s} {a} {b})"
    if op in ("eq", "neq", "le", "ge", "lt", "gt", "gte", "lte"):
        # comparisons in term position: a 1-bit boolean result.
        wa, wb = (_term_width(args[0], widths, memories, functions=functions),
                  _term_width(args[1], widths, memories, functions=functions))
        w = max(wa, wb)
        ai = isinstance(args[0], list) and args[0] and args[0][0] == "add"
        bi = isinstance(args[1], list) and args[1] and args[1][0] == "add"
        a = _term(args[0], widths, env, width=(w if ai else None),
                  memories=memories, functions=functions)
        b = _term(args[1], widths, env, width=(w if bi else None),
                  memories=memories, functions=functions)
        wae = w if ai else wa
        wbe = w if bi else wb
        if wae < w:
            a = f"((_ zero_extend {w - wae}) {a})"
        if wbe < w:
            b = f"((_ zero_extend {w - wbe}) {b})"
        if op == "eq":
            return f"(ite (= {a} {b}) #b1 #b0)"
        if op == "neq":
            return f"(ite (not (= {a} {b})) #b1 #b0)"
        f = {"le": "bvule", "ge": "bvuge", "lt": "bvult", "gt": "bvugt"}[op]
        return f"(ite ({f} {a} {b}) #b1 #b0)"
    raise ValueError(f"unsupported term op {op}")


def _pred(pred, widths: Dict[str, int], env: Dict[str, str],
          memories: Optional[Dict[str, "tuple[int, int]"]] = None,
          functions: Optional[Dict[str, "tuple[list, int]"]] = None) -> str:
    """S-expression predicate -> SMT-LIB Bool expression string."""
    if isinstance(pred, str):
        pred = parse_sexpr(pred)
    if isinstance(pred, bool):
        return "true" if pred else "false"
    if isinstance(pred, str):
        if pred in widths and widths[pred] == 1:
            return f"(= {env[pred]} #b1)"
        if pred.startswith("__primed_"):
            # Two-state transition operands rewrite (read X) to __primed_X;
            # a bare boolean primed state is a predicate just like X itself.
            base = pred[len("__primed_"):]
            if base in widths and widths[base] == 1:
                return f"(= {env[pred]} #b1)"
        raise ValueError(f"unsupported bare predicate {pred!r}")
    if not isinstance(pred, list):
        raise ValueError(f"malformed predicate {pred!r}")

    op, args = pred[0], pred[1:]
    if op == "read":
        # a signal as a predicate: 1-bit equality to #b1.
        return f"(= {env[args[0]]} #b1)"
    if op in ("and", "or"):
        # n-ary: `(and a b c)` folds like the ISIR expression grammar allows.
        parts = [_pred(a, widths, env, memories=memories, functions=functions)
                 for a in args]
        if not parts:
            return "true" if op == "and" else "false"
        if len(parts) == 1:
            return parts[0]
        return f"({op} " + " ".join(parts) + ")"
    if op == "not":
        a = _pred(args[0], widths, env, memories=memories, functions=functions)
        return f"(not {a})"
    if op == "implies":
        a = _pred(args[0], widths, env, memories=memories, functions=functions)
        b = _pred(args[1], widths, env, memories=memories, functions=functions)
        return f"(=> {a} {b})"
    if op in ("eq", "neq", "le", "ge", "lt", "gt", "gte", "lte"):
        # comparison: coerce both operands to the max width (a wider constant,
        # e.g. `(lt count 16)` with a 4-bit count, widens the operand).
        wa, wb = (_term_width(args[0], widths, memories, functions=functions),
                  _term_width(args[1], widths, memories, functions=functions))
        w = max(wa, wb)
        ai = isinstance(args[0], list) and args[0] and args[0][0] == "add"
        bi = isinstance(args[1], list) and args[1] and args[1][0] == "add"
        a = _term(args[0], widths, env, width=(w if ai else None),
                  memories=memories, functions=functions)
        b = _term(args[1], widths, env, width=(w if bi else None),
                  memories=memories, functions=functions)
        wae = w if ai else wa
        wbe = w if bi else wb
        if wae < w:
            a = f"((_ zero_extend {w - wae}) {a})"
        if wbe < w:
            b = f"((_ zero_extend {w - wbe}) {b})"
        if op == "eq":
            return f"(= {a} {b})"
        if op == "neq":
            return f"(not (= {a} {b}))"
        f = {"le": "bvule", "lte": "bvule", "ge": "bvuge", "gte": "bvuge",
             "lt": "bvult", "gt": "bvugt"}[op]
        return f"({f} {a} {b})"
    if op == "mem_read" and len(args) == 2:
        # A bare memory read in predicate position: the selected element is a
        # 1-bit value (flag memories); anything wider is not a proposition.
        mem = args[0]
        if mem not in memories:
            raise ValueError(f"unknown memory {mem}")
        elem_w, addr_w = memories[mem]
        if elem_w != 1:
            raise ValueError(
                f"mem_read predicate requires 1-bit elements, got {elem_w}")
        idx = _term(args[1], widths, env, memories=memories, functions=functions)
        idx = _coerce(idx, _term_width(args[1], widths, memories, functions=functions), addr_w)
        _depth = getattr(memories[mem], "depth", None)
        if _depth and int(_depth) < (1 << addr_w):
            return (f"(ite (bvult {idx} (_ bv{int(_depth)} {addr_w})) "
                    f"(= (select {env[mem]} {idx}) #b1) false)")
        return f"(= (select {env[mem]} {idx}) #b1)"
    if op == "const":
        return "true" if int(args[0]) else "false"
    raise ValueError(f"unsupported predicate op {op}")


def _declare(env: Dict[str, str], widths: Dict[str, int],
             memories: Optional[Dict[str, "tuple[int, int]"]] = None,
             functions: Optional[Dict[str, "tuple[list, int]"]] = None) -> List[str]:
    lines = []
    for name, w in widths.items():
        v = name.replace("'", "_p")
        env[name] = v
        lines.append(f"(declare-const {v} (_ BitVec {w}))")
    for name, (elem_w, addr_w) in (memories or {}).items():
        v = name.replace("'", "_p")
        env[name] = v
        lines.append(f"(declare-const {v} (Array (_ BitVec {addr_w}) (_ BitVec {elem_w})))")
    for name, (param_ws, ret_w) in (functions or {}).items():
        sig = " ".join(f"(_ BitVec {w})" for w in param_ws)
        lines.append(f"(declare-fun f_{name} ({sig}) (_ BitVec {ret_w}))")
    return lines


def _always_common(transitions, mem_transitions, widths, memories,
                   functions=None, assumes=None):
    """Declarations + T(s,s') + assumptions — the preamble shared by every
    always-kind query (base/step/model) for one design."""
    env: Dict[str, str] = {}
    decls = _declare(env, widths, memories, functions=functions)
    primed: Dict[str, str] = dict(env)
    asserts = []
    for name, nxt in transitions.items():
        w = widths[name]
        p = name.replace("'", "_p") + "n"
        primed[name] = p
        decls.append(f"(declare-const {p} (_ BitVec {w}))")
        asserts.append(f"(assert (= {p} {_term_at_width(nxt, w, widths, env, memories=memories, functions=functions)}))")
    for mem, nxt in (mem_transitions or {}).items():
        elem_w, addr_w = memories[mem]
        p = mem.replace("'", "_p") + "n"
        primed[mem] = p
        decls.append(f"(declare-const {p} (Array (_ BitVec {addr_w}) (_ BitVec {elem_w})))")
        asserts.append(f"(assert (= {p} {_term(nxt, widths, env, memories=memories, functions=functions)}))")
    asserts += _render_assumes(assumes, widths, env, memories=memories, functions=functions)
    asserts += _render_assumes(assumes, widths, primed, memories=memories, functions=functions)
    return decls, asserts, env, primed


def _always_query_asserts(inv_pred, init_values, widths, memories, env, primed,
                          functions=None, blocked_cubes=None, base=False):
    """The property-specific asserts for one always-kind query:
    BASE: init(s) ∧ ¬Inv(s); STEP: Inv(s) ∧ ¬Inv(s') ∧ ¬blocked cubes."""
    asserts = []
    if base:
        for name, val in init_values.items():
            if name in memories:
                continue
            w = widths[name]
            asserts.append(f"(assert (= {env[name]} (_ bv{val} {w})))")
        # Memory arrays have no per-element init in the register init map.
        # Keep the incremental always-query path consistent with
        # _base_entail_memory: initial memory is the zero-filled array.
        for name, (elem_w, addr_w) in (memories or {}).items():
            asserts.append(
                f"(assert (= {env[name]} ((as const "
                f"(Array (_ BitVec {addr_w}) (_ BitVec {elem_w}))) "
                f"(_ bv0 {elem_w}))))"
            )
        asserts.append(f"(assert (not {_pred(inv_pred, widths, env, memories=memories, functions=functions)}))")
    else:
        asserts.append(f"(assert {_pred(inv_pred, widths, env, memories=memories, functions=functions)})")
        asserts.append(f"(assert (not {_pred(inv_pred, widths, primed, memories=memories, functions=functions)}))")
        for cube in (blocked_cubes or []):
            parts = [_pred(["eq", ["read", n], v], widths, env, functions=functions)
                     for n, v in sorted(cube.items())]
            conj = parts[0]
            for p2 in parts[1:]:
                conj = f"(and {conj} {p2})"
            asserts.append(f"(assert (not {conj}))")
    return asserts


def solve_smt_ind_step_with_memory(inv_pred, transitions: Dict[str, str],
                                   mem_transitions: Dict[str, str],
                                   widths, memories,
                                   functions: Optional[Dict[str, "tuple[list, int]"]] = None,
                                   assumes=None) -> str:
    """IND_STEP for a memory-bearing design (QF_ABV): Inv ∧ T ∧ ¬Inv'."""
    decls, pre_asserts, env, primed = _always_common(
        transitions, mem_transitions, widths, memories,
        functions=functions, assumes=assumes)
    asserts = pre_asserts + _always_query_asserts(
        inv_pred, {}, widths, memories, env, primed,
        functions=functions, base=False)
    return _run_smt(decls + asserts,
                    logic=("QF_AUFBV" if functions else "QF_ABV"),
                    timeout=300)


def solve_smt_base_entail(init_values: Dict[str, int], inv_pred, widths,
                          functions: Optional[Dict[str, "tuple[list, int]"]] = None,
                          assumes=None) -> str:
    decls, pre_asserts, env, primed = _always_common({}, {}, widths, {},
                                                     functions=functions, assumes=assumes)
    asserts = pre_asserts + _always_query_asserts(
        inv_pred, init_values, widths, {}, env, primed, functions=functions,
        base=True)
    return _run_smt(decls + asserts, logic=("QF_AUFBV" if functions else "QF_ABV"))


def solve_smt_ind_step(inv_pred, transitions: Dict[str, str], widths,
                       functions: Optional[Dict[str, "tuple[list, int]"]] = None,
                       assumes=None) -> str:
    decls, pre_asserts, env, primed = _always_common(
        transitions, {}, widths, {}, functions=functions, assumes=assumes)
    asserts = pre_asserts + _always_query_asserts(
        inv_pred, {}, widths, {}, env, primed, functions=functions, base=False)
    return _run_smt(decls + asserts, logic=("QF_AUFBV" if functions else "QF_ABV"))


def solve_smt_ind_step_model(inv_pred, transitions: Dict[str, str], widths,
                             blocked_cubes=None,
                             functions: Optional[Dict[str, "tuple[list, int]"]] = None,
                             assumes=None):
    """IND_STEP with the (s, s') models.

    Returns ``(status, s_state, s_prime_state)``; when SAT, both states are
    ``{name: int}`` mappings from the model; otherwise they are None.
    ``blocked_cubes`` (optional) is a list of ``{name: int}`` cubes whose
    conjunctions are asserted false (model blocking for multi-CTI seeding).
    """
    env: Dict[str, str] = {}
    decls = _declare(env, widths, functions=functions)
    asserts = [f"(assert {_pred(inv_pred, widths, env, functions=functions)})"]
    primed: Dict[str, str] = dict(env)
    for name, nxt in transitions.items():
        w = widths[name]
        p = name.replace("'", "_p") + "n"
        primed[name] = p
        decls.append(f"(declare-const {p} (_ BitVec {w}))")
        asserts.append(f"(assert (= {p} {_term_at_width(nxt, w, widths, env, functions=functions)}))")
    asserts += _render_assumes(assumes, widths, env, functions=functions)
    asserts += _render_assumes(assumes, widths, primed, functions=functions)
    asserts.append(f"(assert (not {_pred(inv_pred, widths, primed, functions=functions)}))")
    for cube in (blocked_cubes or []):
        parts = [_pred(["eq", ["read", n], v], widths, env, functions=functions)
                 for n, v in sorted(cube.items())]
        conj = parts[0]
        for p in parts[1:]:
            conj = f"(and {conj} {p})"
        asserts.append(f"(assert (not {conj}))")

    names = " ".join(f"{env[n]} {primed[n]}" for n in widths)
    body = (f"(set-logic {'QF_AUFBV' if functions else 'QF_ABV'})\n" + "\n".join(decls + asserts) +
            "\n(check-sat)\n(get-value (" + names + "))\n")
    out = _z3_run_body(body, 60)
    if out is None:
        with tempfile.NamedTemporaryFile("w", suffix=".smt2", delete=False) as f:
            f.write(body)
            path = Path(f.name)
        try:
            proc = subprocess.run(["z3", str(path)], capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            return ("unknown", None, None)
        out = proc.stdout
    if out.startswith("unsat"):
        return ("unsat", None, None)
    if out.startswith("sat"):
        s_state: Dict[str, int] = {}
        s_prime: Dict[str, int] = {}
        for name, w in widths.items():
            m = re.search(r"\(\(?" + re.escape(env[name]) + r"\s+#([bx])([0-9a-fA-F]+)\)", out)
            if m:
                s_state[name] = int(m.group(2), {"b": 2, "x": 16}[m.group(1)])
            m = re.search(r"\(\(?" + re.escape(primed[name]) + r"\s+#([bx])([0-9a-fA-F]+)\)", out)
            if m:
                s_prime[name] = int(m.group(2), {"b": 2, "x": 16}[m.group(1)])
        return ("sat", s_state, s_prime)
    dump = _dump_failed_model_query(body)
    logger.warning("SMT CTI model query failed (no sat/unsat verdict): %s%s",
                   out[:400], f" — query saved to {dump}" if dump else "")
    return ("unknown", None, None)


def solve_smt_reachability(init_values: Dict[str, int], transitions: Dict[str, str],
                           widths, target_pred, depth: int,
                           functions: Optional[Dict[str, "tuple[list, int]"]] = None,
                           assumes=None) -> str:
    """Bounded reachability: Init ∧ (∃ j ≤ depth: target(s_j)).

    SAT means ``target_pred`` is reachable within ``depth`` steps; UNSAT means it
    is unreachable up to that bound (bounded, not unbounded, unreachability).
    """
    env: Dict[str, str] = {}
    decls = _declare(env, widths, functions=functions)
    asserts = []
    for name, val in init_values.items():
        w = widths[name]
        asserts.append(f"(assert (= {env[name]} (_ bv{val} {w})))")

    asserts += _render_assumes(assumes, widths, env, functions=functions)
    target_at_steps = [f"{_pred(target_pred, widths, env, functions=functions)}"]  # step 0
    cur: Dict[str, str] = dict(env)
    for step in range(depth):
        nxt: Dict[str, str] = {}
        for name in widths:
            var = f"{name}_{step}"
            nxt[name] = var
            decls.append(f"(declare-const {var} (_ BitVec {widths[name]}))")
        for name, nxt_expr in transitions.items():
            asserts.append(f"(assert (= {nxt[name]} {_term_at_width(nxt_expr, widths[name], widths, cur, functions=functions)}))")
        asserts += _render_assumes(assumes, widths, cur, functions=functions)
        cur = nxt
        target_at_steps.append(f"{_pred(target_pred, widths, cur, functions=functions)}")

    # the target is reachable at some step j <= depth.
    asserts.append(f"(assert (or {' '.join(target_at_steps)}))")
    return _run_smt(decls + asserts, logic=("QF_AUFBV" if functions else "QF_ABV"))


def solve_smt_bad_cube_step(local_blocks, transitions: Dict[str, str],
                            widths, cube_pred: str,
                            functions: Optional[Dict[str, "tuple[list, int]"]] = None) -> str:
    """BAD_CUBE_STEP(F, b) = F(s) ∧ ¬b(s) ∧ T(s, s') ∧ b(s').

    UNSAT means ``¬b`` is inductive relative to the local blocking clauses F.
    ``local_blocks`` are S-expression predicates over the current state.
    """
    env: Dict[str, str] = {}
    decls = _declare(env, widths, functions=functions)
    asserts = []
    for block in local_blocks:
        asserts.append(f"(assert {_pred(block, widths, env, functions=functions)})")
    asserts.append(f"(assert (not {_pred(cube_pred, widths, env, functions=functions)}))")

    primed: Dict[str, str] = dict(env)
    for name, nxt in transitions.items():
        w = widths[name]
        p = name.replace("'", "_p") + "n"
        primed[name] = p
        decls.append(f"(declare-const {p} (_ BitVec {w}))")
        asserts.append(f"(assert (= {p} {_term_at_width(nxt, w, widths, env, functions=functions)}))")

    asserts.append(f"(assert {_pred(cube_pred, widths, primed, functions=functions)})")
    return _run_smt(decls + asserts, logic=("QF_AUFBV" if functions else "QF_ABV"))


def solve_smt_bad_cube_step_model(local_blocks, transitions: Dict[str, str],
                                  widths, cube_pred: str,
                                  functions: Optional[Dict[str, "tuple[list, int]"]] = None):
    """BAD_CUBE_STEP with the predecessor-state model.

    Returns ``(status, state)``: when SAT, ``state`` is a ``{name: int}`` mapping
    of the predecessor state ``s`` from the model; otherwise ``state`` is None.
    """
    env: Dict[str, str] = {}
    decls = _declare(env, widths, functions=functions)
    asserts = []
    for block in local_blocks:
        asserts.append(f"(assert {_pred(block, widths, env, functions=functions)})")
    asserts.append(f"(assert (not {_pred(cube_pred, widths, env, functions=functions)}))")

    primed: Dict[str, str] = dict(env)
    for name, nxt in transitions.items():
        w = widths[name]
        p = name.replace("'", "_p") + "n"
        primed[name] = p
        decls.append(f"(declare-const {p} (_ BitVec {w}))")
        asserts.append(f"(assert (= {p} {_term_at_width(nxt, w, widths, env, functions=functions)}))")

    asserts.append(f"(assert {_pred(cube_pred, widths, primed, functions=functions)})")

    names = " ".join(f"{env[n]}" for n in widths)
    body = (f"(set-logic {'QF_AUFBV' if functions else 'QF_ABV'})\n" + "\n".join(decls + asserts) +
            "\n(check-sat)\n(get-value (" + names + "))\n")
    out = _z3_run_body(body, 60)
    if out is None:
        with tempfile.NamedTemporaryFile("w", suffix=".smt2", delete=False) as f:
            f.write(body)
            path = Path(f.name)
        try:
            proc = subprocess.run(["z3", str(path)], capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            return ("unknown", None)
        out = proc.stdout
    if out.startswith("unsat"):
        return ("unsat", None)
    if out.startswith("sat"):
        state: Dict[str, int] = {}
        for name, w in widths.items():
            m = re.search(r"\(\(?" + re.escape(env[name]) + r"\s+#x([0-9a-f]+)\)", out)
            if m:
                state[name] = int(m.group(1), 16)
        return ("sat", state)
    return ("unknown", None)


# Canonical operator surface of the SMT encoder: every op the term/predicate
# lowering dispatches on.  mc_smt's classifier admits exactly this set (plus
# memories), and the drift-guard test asserts each op still renders.
SMT_SUPPORTED_OPS = frozenset({
    "read", "prev", "mem_read", "mem_write", "const", "add", "sub", "ite",
    "and", "or", "xor", "not", "implies",
    "eq", "neq", "le", "lte", "ge", "gte", "lt", "gt",
    "slice", "concat", "mul", "mul_full", "div", "mod", "rem",
    "shl", "shr", "ashr", "lshift", "rshift", "clamp", "min", "max",
})


def _coerce(rendered: str, tw: int, w: int) -> str:
    """Wrap/extend `rendered` (of natural width `tw`) to exactly `w` bits."""
    if tw > w:
        return f"((_ extract {w - 1} 0) {rendered})"
    if tw < w:
        return f"((_ zero_extend {w - tw}) {rendered})"
    return rendered


def _render_assumes(assumes, widths, env, memories=None, functions=None) -> List[str]:
    """Render the spec's assume-directive S-expressions at the given env."""
    out = []
    for a in (assumes or []):
        parsed = parse_sexpr(a) if isinstance(a, str) else a
        out.append(f"(assert {_pred(parsed, widths, env, memories=memories, functions=functions)})")
    return out


def _term_at_width(expr, w, widths, env, memories=None, functions=None) -> str:
    """Render `expr` and coerce the result to exactly `w` bits.

    Register next-states must wrap to the register width (the nat model's
    `mod 2^w` semantics); without this, a widened sub-expression (e.g. a UF
    returning 20 bits into a 16-bit register) produces an ill-sorted equality.
    """
    rendered = _term(expr, widths, env, memories=memories, functions=functions)
    tw = _term_width(expr, widths, memories, functions=functions)
    return _coerce(rendered, tw, w)


def _rewrite_transition_operand(expr, primed_env):
    """Two-state operand rewrite: `(read X)` -> the primed state's var,
    `(prev X)` -> the current state's var (a bare name resolving in env)."""
    if isinstance(expr, list):
        if len(expr) == 2 and expr[0] == "read" and expr[1] in primed_env:
            return f"__primed_{expr[1]}"
        if len(expr) == 2 and expr[0] == "prev":
            return expr[1]
        return [_rewrite_transition_operand(e, primed_env) for e in expr]
    return expr


def _transition_common(transitions, mem_transitions, widths, memories,
                       functions, assumes):
    """Declarations + the T(s,s') asserts + the environment assumptions — the
    design-level preamble shared by every transition query."""
    env = {n: n for n in widths}
    primed = {n: n + "n" for n in widths}
    # Memory names are separate SMT arrays (declared below) but must also be
    # resolvable through env/primed so mem_read/mem_write terms don't KeyError.
    for _m in (memories or {}):
        env[_m] = _m
        primed[_m] = _m + "n"
    decls = []
    for n, w in widths.items():
        decls.append(f"(declare-const {n} (_ BitVec {w}))")
        decls.append(f"(declare-const {n}n (_ BitVec {w}))")
    if memories:
        for mem, (elem_w, addr_w) in memories.items():
            decls.append(f"(declare-const {mem} (Array (_ BitVec {addr_w}) (_ BitVec {elem_w})))")
            decls.append(f"(declare-const {mem}n (Array (_ BitVec {addr_w}) (_ BitVec {elem_w})))")
    primed_mem = {m: m + "n" for m in (memories or {})}
    asserts = []
    for n, nxt in transitions.items():
        w = widths[n]
        asserts.append(f"(assert (= {primed[n]} {_term_at_width(nxt, w, widths, env, memories=memories, functions=functions)}))")
    for mem, expr in (mem_transitions or {}).items():
        # `expr` is the whole next-state array term (an ite chain of stores,
        # or the identity read): render it like the always path does.
        asserts.append(
            f"(assert (= {primed_mem[mem]} "
            f"{_term(expr, widths, env, memories=memories, functions=functions)}))")
    asserts += _render_assumes(assumes, widths, env, memories, functions)
    asserts += _render_assumes(assumes, widths, primed, memories, functions)
    return decls, asserts, env, primed, primed_mem


def _transition_query_asserts(operand, cond_pred, init_values, widths,
                              memories, env, primed, primed_mem, functions,
                              blocked_cubes, base: bool):
    """The property-specific asserts for one transition query."""
    merged_env = dict(env)
    merged_env.update({f"__primed_{n}": v for n, v in primed.items()})
    for m in (memories or {}):
        merged_env[f"__primed_{m}"] = primed_mem[m]
    asserts = []
    if base:
        # Initial memories are the zero-filled arrays (matching the reference
        # interpreter and _base_entail_memory).
        for name, (elem_w, addr_w) in (memories or {}).items():
            asserts.append(
                f"(assert (= {env[name]} ((as const "
                f"(Array (_ BitVec {addr_w}) (_ BitVec {elem_w}))) "
                f"(_ bv0 {elem_w}))))"
            )
    if base and init_values:
        for n, v in init_values.items():
            w = widths[n]
            if n in memories:
                continue
            if isinstance(v, bool):
                asserts.append(f"(assert (= {env[n]} {'#b1' if v else '#b0'}))")
            else:
                asserts.append(f"(assert (= {env[n]} (_ bv{v} {w})))")
    if cond_pred is not None:
        asserts.append(f"(assert {_pred(cond_pred, widths, env, memories=memories, functions=functions)})")
    # Only STATE names have a primed (next-state) variable; inputs are not
    # stateful, so `(read input)` in an operand must stay the same input
    # (priming it to an unconstrained `__primed_input` gives a spurious result).
    _state_primed = {k: v for k, v in primed.items() if k in init_values}
    rewritten = _rewrite_transition_operand(operand, _state_primed)
    asserts.append(f"(assert (not {_pred(rewritten, widths, merged_env, memories=memories, functions=functions)}))")
    for cube in (blocked_cubes or []):
        if isinstance(cube, tuple) and len(cube) == 2:
            _regs, _memobs = cube
        else:
            _regs, _memobs = cube, None
        parts = [_pred(["eq", ["read", n], v], widths, merged_env,
                       functions=functions)
                 for n, v in sorted((_regs or {}).items())]
        for (m, idx), v in sorted((_memobs or {}).items()):
            parts.append(_pred(f"(eq (mem_read {m} {idx}) {v})", widths,
                               merged_env, memories=memories,
                               functions=functions))
        if not parts:
            continue
        conj = parts[0]
        for p2 in parts[1:]:
            conj = f"(and {conj} {p2})"
        asserts.append(f"(assert (not {conj}))")
    return asserts


def _transition_asserts(operand, cond_pred, init_values, transitions,
                        mem_transitions, widths, memories, functions, assumes,
                        blocked_cubes, base: bool):
    """Declarations + asserts for the transition-kind queries.

    BASE and STEP both assert cond(s), T(s, s') and
    ``not operand[read->s', prev->s]``; BASE also asserts init(s).
    """
    decls, asserts, env, primed, primed_mem = _transition_common(
        transitions, mem_transitions, widths, memories, functions, assumes)
    asserts += _transition_query_asserts(
        operand, cond_pred, init_values, widths, memories, env, primed,
        primed_mem, functions, blocked_cubes, base)
    names = " ".join(f"{env[n]} {primed[n]}" for n in widths)
    return decls, asserts, names, env, primed


def solve_smt_transition_base(operand, cond_pred, init_values, transitions,
                              mem_transitions, widths, memories, functions=None,
                              assumes=None) -> str:
    decls, asserts, _, _, _ = _transition_asserts(
        operand, cond_pred, init_values, transitions, mem_transitions, widths,
        memories, functions, assumes, None, base=True)
    return _run_smt(decls + asserts, "QF_AUFBV" if functions else "QF_ABV")


def solve_smt_transition_step(operand, cond_pred, init_values, transitions,
                              mem_transitions, widths, memories, functions=None,
                              assumes=None, blocked_cubes=None) -> str:
    decls, asserts, _, _, _ = _transition_asserts(
        operand, cond_pred, init_values, transitions, mem_transitions, widths,
        memories, functions, assumes, blocked_cubes, base=False)
    return _run_smt(decls + asserts, "QF_AUFBV" if functions else "QF_ABV")


def solve_smt_transition_step_model(operand, cond_pred, init_values,
                                    transitions, mem_transitions, widths,
                                    memories, functions=None, assumes=None,
                                    blocked_cubes=None):
    decls, asserts, names, env, primed = _transition_asserts(
        operand, cond_pred, init_values, transitions, mem_transitions, widths,
        memories, functions, assumes, blocked_cubes, base=False)
    body = (f"(set-logic {'QF_AUFBV' if functions else 'QF_ABV'})\n" +
            "\n".join(decls + asserts) + "\n(check-sat)\n(get-value (" + names + "))\n")
    out = _z3_run_body(body, 60)
    if out is None:
        with tempfile.NamedTemporaryFile("w", suffix=".smt2", delete=False) as f:
            f.write(body)
            path = Path(f.name)
        try:
            proc = subprocess.run(["z3", str(path)], capture_output=True, text=True,
                                  timeout=60)
        except Exception:
            return "unknown", None, None
        out = proc.stdout
    out = out.strip()
    if not out.startswith("sat"):
        _dump_failed_model_query(body)
        return ("unsat" if out.startswith("unsat") else "unknown"), None, None
    def parse_vals(bindings):
        vals = {}
        for n, v in bindings.items():
            m = re.search(rf"\({v}\s+(_ bv\d+ \d+|#b[01])\)", out)
            if m:
                vals[n] = (int(m.group(1).split()[1])
                           if m.group(1).startswith("_ bv")
                           else (1 if m.group(1) == "#b1" else 0))
        return vals
    return "sat", parse_vals(env), parse_vals(primed)


def _run_smt(decls_and_asserts: List[str], logic: str = "QF_ABV",
             timeout: int = 60) -> str:
    body = f"(set-logic {logic})\n" + "\n".join(decls_and_asserts) + "\n(check-sat)\n"
    out = _z3_run_body(body, timeout)
    if out is None:
        with tempfile.NamedTemporaryFile("w", suffix=".smt2", delete=False) as f:
            f.write(body)
            path = Path(f.name)
        try:
            proc = subprocess.run(["z3", str(path)], capture_output=True, text=True,
                                  timeout=timeout)
        except FileNotFoundError:
            logger.warning("z3 binary not found; SMT query failed.")
            return "unknown"
        except subprocess.TimeoutExpired:
            logger.warning("z3 timed out after %ds on a %s query.", timeout, logic)
            return "unknown"
        out = proc.stdout
    out = out.strip()
    if out == "sat":
        return "sat"
    if out == "unsat":
        return "unsat"
    # Diagnose `unknown`: list the constructs z3 cannot decide in the chosen
    # logic (unquantified nonlinear/mixed-sort terms dominate in practice).
    suspects = sorted({
        op for op in ("mod", "div", "rem", "pow", "expt", "concat", "extract",
                      "bv2nat", "int2bv", "to_int", "to_real", "forall", "exists")
        if re.search(rf"\({op}\b", body)
    })
    if suspects:
        logger.warning("z3 'unknown' likely from constructs: %s", ", ".join(suspects))
    dump = _dump_failed_model_query(body)
    detail = (proc.stderr or "").strip() or "(no stderr)"
    logger.warning(
        "z3 returned '%s' on a %s query: %s%s",
        out or "(empty)", logic, detail[:300],
        f" — query saved to {dump}" if dump else "")
    return "unknown"




def _parse_model_values(out: str) -> List[int]:
    """Parse z3 `(get-value (...))` output into the ordered list of int values.

    The terms are not re-parsed (the emission order is the get-value order).
    Handles `#b...`, `#x...` and `(_ bvN W)` constant forms.
    """
    txt = out.strip()
    if txt.startswith("sat"):
        txt = txt[3:]
    tokens = re.findall(r"\(|\)|[^\s()]+", txt)
    stack: List[list] = [[]]
    for tok in tokens:
        if tok == "(":
            stack.append([])
        elif tok == ")":
            if len(stack) > 1:
                node = stack.pop()
                stack[-1].append(node)
        else:
            stack[-1].append(tok)
    top = stack[0]
    if len(top) == 1 and isinstance(top[0], list):
        top = top[0]
    vals: List[int] = []
    for pair in top:
        if not (isinstance(pair, list) and len(pair) == 2):
            continue
        v = pair[1]
        if isinstance(v, str):
            if v.startswith("#x"):
                vals.append(int(v[2:], 16))
            elif v.startswith("#b"):
                vals.append(int(v[2:], 2))
            else:
                try:
                    vals.append(int(v))
                except ValueError:
                    vals.append(0)
        elif isinstance(v, list) and len(v) == 2 and v[0] == "_":
            # (_ bvN W) is tokenised as ['_', 'bvN', 'W']
            pass
        elif isinstance(v, list) and len(v) == 3 and v[0] == "_":
            tok = v[1]
            if isinstance(tok, str) and tok.startswith("bv"):
                vals.append(int(tok[2:]))
            else:
                vals.append(0)
        else:
            vals.append(0)
    return vals

def _collect_mem_selects(expr, memories) -> List[Tuple[str, object]]:
    """Return the `(mem, idx-expr)` pairs for every `mem_read` in `expr`."""
    pairs: List[Tuple[str, object]] = []
    if isinstance(expr, str):
        expr = parse_sexpr(expr)

    def walk(e):
        if isinstance(e, list) and e:
            if e[0] == "mem_read" and len(e) == 3 and e[1] in memories:
                pairs.append((e[1], e[2]))
            for a in e:
                walk(a)
    walk(expr)
    return pairs


def solve_smt_ind_step_model_with_memory(
        inv_pred, transitions: Dict[str, str], mem_transitions: Dict[str, str],
        widths, memories, blocked_cubes=None,
        functions: Optional[Dict[str, "tuple[list, int]"]] = None,
        assumes=None):
    """IND_STEP with models for memory-bearing designs.

    ``blocked_cubes`` (optional) is a list of cubes whose conjunctions are
    asserted false at the current state (model blocking for multi-CTI search);
    each cube is ``(registers, memory_observations)`` with registers a
    ``{name: int}`` mapping and memory_observations a
    ``{(mem, idx-expr): int}`` mapping.
    """
    env: Dict[str, str] = {}
    decls = _declare(env, widths, memories, functions=functions)
    asserts = [f"(assert {_pred(inv_pred, widths, env, memories, functions=functions)})"]
    primed: Dict[str, str] = dict(env)
    for name, nxt in transitions.items():
        w = widths[name]
        p = name.replace("'", "_p") + "n"
        primed[name] = p
        decls.append(f"(declare-const {p} (_ BitVec {w}))")
        asserts.append(f"(assert (= {p} {_term_at_width(nxt, w, widths, env, memories=memories, functions=functions)}))")
    for mem, nxt in mem_transitions.items():
        elem_w, addr_w = memories[mem]
        p = mem.replace("'", "_p") + "n"
        primed[mem] = p
        decls.append(f"(declare-const {p} (Array (_ BitVec {addr_w}) (_ BitVec {elem_w})))")
        asserts.append(f"(assert (= {p} {_term(nxt, widths, env, memories=memories, functions=functions)}))")
    asserts += _render_assumes(assumes, widths, env, memories=memories, functions=functions)
    asserts += _render_assumes(assumes, widths, primed, memories=memories, functions=functions)
    asserts.append(f"(assert (not {_pred(inv_pred, widths, primed, memories, functions=functions)}))")
    for cube in (blocked_cubes or []):
        regs, mem_obs = cube
        parts = [_pred(f"(eq (read {n}) {v})", widths, env, memories=memories, functions=functions)
                 for n, v in sorted(regs.items())]
        parts += [_pred(f"(eq (mem_read {m} {idx}) {v})", widths, env, memories=memories, functions=functions)
                  for (m, idx), v in sorted(mem_obs.items())]
        conj = parts[0]
        for part in parts[1:]:
            conj = f"(and {conj} {part})"
        asserts.append(f"(assert (not {conj}))")

    pairs: List[Tuple[str, object]] = []
    for text in ([inv_pred] + list(transitions.values()) + list(mem_transitions.values())):
        for pair in _collect_mem_selects(text, memories):
            if pair not in pairs:
                pairs.append(pair)

    get_terms = [f"{env[n]} {primed[n]}" for n in widths]
    for mem, idx in pairs:
        _e, addr_w = memories[mem]
        get_terms.append(f"(select {env[mem]} {_term_at_width(idx, addr_w, widths, env, memories=memories, functions=functions)})")
        get_terms.append(f"(select {primed[mem]} {_term_at_width(idx, addr_w, widths, primed, memories=memories, functions=functions)})")

    body = (f"(set-logic {'QF_AUFBV' if functions else 'QF_ABV'})\n" + "\n".join(decls + asserts) +
            "\n(check-sat)\n(get-value (" + " ".join(get_terms) + "))\n")
    out = _z3_run_body(body, 60)
    if out is None:
        with tempfile.NamedTemporaryFile("w", suffix=".smt2", delete=False) as f:
            f.write(body)
            path = Path(f.name)
        try:
            proc = subprocess.run(["z3", str(path)], capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            return ("unknown", None, None, None, None)
        out = proc.stdout
    if out.startswith("unsat"):
        return ("unsat", None, None, None, None)
    if out.startswith("sat"):
        vals = _parse_model_values(out)
        s_state: Dict[str, int] = {}
        s_prime: Dict[str, int] = {}
        s_mem: Dict[Tuple[str, str], int] = {}
        s_prime_mem: Dict[Tuple[str, str], int] = {}
        i = 0
        for name in widths:
            if i < len(vals):
                s_state[name] = vals[i]; i += 1
            if i < len(vals):
                s_prime[name] = vals[i]; i += 1
        for mem, idx in pairs:
            idx_str = sexpr_render(idx)
            if i < len(vals):
                s_mem[(mem, idx_str)] = vals[i]; i += 1
            if i < len(vals):
                s_prime_mem[(mem, idx_str)] = vals[i]; i += 1
        return ("sat", s_state, s_prime, s_mem, s_prime_mem)
    dump = _dump_failed_model_query(body)
    logger.warning("SMT CTI model query failed (no sat/unsat verdict): %s%s",
                   out[:400], f" — query saved to {dump}" if dump else "")
    return ("unknown", None, None, None, None)


def sexpr_render(expr) -> str:
    """Render a parsed S-expression back to its string form."""
    if isinstance(expr, list):
        return "(" + " ".join(sexpr_render(x) for x in expr) + ")"
    return str(expr)


def solve_smt_reachability_with_memory(
        init_values: Dict[str, int], transitions: Dict[str, str],
        mem_transitions: Dict[str, str], widths, memories,
        target_pred: str, depth: int,
        functions: Optional[Dict[str, "tuple[list, int]"]] = None,
        assumes=None, timeout: int = 60) -> str:
    """Bounded reachability for memory-bearing designs (arrays per step).

    SAT = `target_pred` reachable within `depth`; UNSAT = unreachable up to the
    bound (bounded, not unbounded, unreachability).
    """
    env: Dict[str, str] = {}
    decls = _declare(env, widths, memories, functions=functions)
    asserts = []
    for name, val in init_values.items():
        w = widths[name]
        asserts.append(f"(assert (= {env[name]} (_ bv{val} {w})))")
    for mem, (elem_w, addr_w) in memories.items():
        asserts.append(
            f"(assert (= {env[mem]} ((as const "
            f"(Array (_ BitVec {addr_w}) (_ BitVec {elem_w}))) (_ bv0 {elem_w}))))")

    asserts += _render_assumes(assumes, widths, env, memories=memories, functions=functions)
    target_at_steps = [f"{_pred(target_pred, widths, env, memories, functions=functions)}"]
    cur: Dict[str, str] = dict(env)
    cur_mems: Dict[str, str] = {m: env[m] for m in memories}
    for step in range(depth):
        nxt: Dict[str, str] = {}
        for name in widths:
            var = f"{name}_{step}"
            nxt[name] = var
            decls.append(f"(declare-const {var} (_ BitVec {widths[name]}))")
        nxt_mems: Dict[str, str] = {}
        for mem, (elem_w, addr_w) in memories.items():
            var = f"{mem}_{step}"
            nxt_mems[mem] = var
            decls.append(f"(declare-const {var} (Array (_ BitVec {addr_w}) (_ BitVec {elem_w})))")
        for name, nxt_expr in transitions.items():
            env_rm = dict(cur)
            env_rm.update(cur_mems)
            asserts.append(f"(assert (= {nxt[name]} {_term_at_width(nxt_expr, widths[name], widths, env_rm, memories=memories, functions=functions)}))")
        for mem, nxt_expr in mem_transitions.items():
            env_step = dict(cur)
            env_step.update(cur_mems)
            asserts.append(f"(assert (= {nxt_mems[mem]} {_term(nxt_expr, widths, env_step, memories=memories, functions=functions)}))")
        cur = nxt
        cur_mems = nxt_mems
        env_step2 = dict(cur)
        env_step2.update(cur_mems)
        asserts += _render_assumes(assumes, widths, env_step2, memories=memories, functions=functions)
        target_at_steps.append(f"{_pred(target_pred, widths, env_step2, memories, functions=functions)}")

    asserts.append(f"(assert (or {' '.join(target_at_steps)}))")
    return _run_smt(decls + asserts,
                    logic=("QF_AUFBV" if functions else "QF_ABV"), timeout=timeout)
