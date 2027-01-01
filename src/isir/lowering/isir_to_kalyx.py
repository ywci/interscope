# src/isir/lowering/isir_to_kalyx.py
#
# ISIR -> Kalyx design lowering: emits a Coq design file in kalyx's
# `src/coq/designs/` shape (real Kōika frontend DSL inside `{{ ... }}`),
# covering the subset kalyx's registered designs exercise.  Everything else
# fails closed with a reason (the caller skips the kalyx path with a warning).

from typing import Optional
from isir.utils.expr import parse_sexpr


def _sname(name: str) -> str:
    return "K" + "".join(c if c.isalnum() else "_" for c in name)


def _literal(value: int, width: int) -> str:
    return f"|{width}`d{value}|"


def _dsl(expr, regs, widths) -> str:
    """Render a small ISIR action-expression in the Kōika surface DSL."""
    if isinstance(expr, bool):
        return "true" if expr else "false"
    if isinstance(expr, int):
        w = max(1, expr.bit_length())
        for name, rw in widths.items():
            if rw > w:
                w = rw  # match a sibling width when the context is ambiguous
        return _literal(expr, max(1, min(w, 64)))
    if isinstance(expr, str):
        expr = parse_sexpr(expr)
        if isinstance(expr, str):
            for name in regs:
                if name == expr:
                    return f"read0({_sname(name)})"
            return expr
    op, args = expr[0], expr[1:]
    if op == "read" and args and args[0] in regs:
        return f"read0({_sname(args[0])})"
    if op == "const":
        return _literal(int(args[0]), max(1, int(args[0]).bit_length()))
    if op == "add":
        return f"({_dsl(args[0], regs, widths)} + {_dsl(args[1], regs, widths)})"
    if op == "sub":
        return f"({_dsl(args[0], regs, widths)} - {_dsl(args[1], regs, widths)})"
    if op == "and":
        parts = [_dsl(a, regs, widths) for a in args]
        return "(" + " && ".join(parts) + ")"
    if op == "or":
        parts = [_dsl(a, regs, widths) for a in args]
        return "(" + " || ".join(parts) + ")"
    if op == "xor":
        parts = [_dsl(a, regs, widths) for a in args]
        return "(" + " ^ ".join(parts) + ")"
    if op == "eq":
        return f"({_dsl(args[0], regs, widths)} == {_dsl(args[1], regs, widths)})"
    if op == "neq":
        return f"({_dsl(args[0], regs, widths)} != {_dsl(args[1], regs, widths)})"
    if op == "lt":
        return f"({_dsl(args[0], regs, widths)} < {_dsl(args[1], regs, widths)})"
    if op in ("le", "lte"):
        return f"({_dsl(args[0], regs, widths)} <= {_dsl(args[1], regs, widths)})"
    if op == "gt":
        return f"({_dsl(args[0], regs, widths)} > {_dsl(args[1], regs, widths)})"
    if op in ("ge", "gte"):
        return f"({_dsl(args[0], regs, widths)} >= {_dsl(args[1], regs, widths)})"
    if op in ("shl", "lshift"):
        return f"({_dsl(args[0], regs, widths)} << {_dsl(args[1], regs, widths)})"
    if op in ("shr", "rshift"):
        return f"({_dsl(args[0], regs, widths)} >> {_dsl(args[1], regs, widths)})"
    if op == "ashr":
        return f"({_dsl(args[0], regs, widths)} >>> {_dsl(args[1], regs, widths)})"
    if op == "mul":
        return f"({_dsl(args[0], regs, widths)} * {_dsl(args[1], regs, widths)})"
    if op == "ite":
        return (f"(if {_dsl(args[0], regs, widths)} then "
                f"{_dsl(args[1], regs, widths)} else {_dsl(args[2], regs, widths)})")
    raise ValueError(f"unsupported op for kalyx: {op}")


_BINOP_MAP = {
    "add": "add", "sub": "sub", "and": "and", "or": "or", "xor": "xor",
    "eq": "eq", "neq": "neq", "lt": "lt", "le": "le", "lte": "le",
    "gt": "gt", "ge": "ge", "gte": "ge",
    "shl": "lsl", "lshift": "lsl", "shr": "lsr", "rshift": "lsr",
    "ashr": "asr",
}


def _inputs(spec_module):
    return [(getattr(i, "name", "in"), _bits_of(getattr(i, "data_type", "")))
            for i in getattr(spec_module, "inputs", []) or []
            if getattr(i, "direction", "input") == "input"]


def _inputs_cons(inputs) -> str:
    """`(cons ("ra" 32) (cons ("rb" 8) nil))` for the k_inputs field."""
    out = "nil"
    for name, width in reversed(inputs):
        out = f'(cons ("{name}", {width}) {out})'
    return out


def _low_width(expr, widths) -> int:
    """Best-effort width of an ISIR expression (for mul/ite lowering)."""
    if isinstance(expr, bool):
        return 1
    if isinstance(expr, int):
        return max(1, expr.bit_length())
    if isinstance(expr, str):
        e = parse_sexpr(expr)
        if isinstance(e, str):
            return widths.get(e, 1)
        expr = e
    op, args = expr[0], expr[1:]
    if op == "read" and args:
        return widths.get(args[0], 1)
    if op == "var" and args:
        n = args[0]
        return widths.get(n[5:] if n.startswith("snap_") else n, 1)
    if op == "const":
        return max(1, int(args[0]).bit_length())
    if op in ("eq", "neq", "lt", "le", "lte", "gt", "ge", "gte"):
        return 1
    if op in ("add", "sub", "and", "or", "xor", "shl", "shr",
              "lshift", "rshift", "ashr", "mul", "min", "max",
              "div", "mod", "rem"):
        return max(_low_width(args[0], widths), _low_width(args[1], widths))
    if op == "slice" and isinstance(args[1], int) and isinstance(args[2], int):
        return args[1] - args[2] + 1
    if op == "mul_full":
        return _low_width(args[0], widths) + _low_width(args[1], widths)
    if op == "concat" and len(args) >= 2:
        return _low_width(args[0], widths) + _low_width(args[1], widths)
    if op == "clamp":
        # (clamp mode a b): result width is the narrower operand (the bound),
        # matching smt_encode._term_width.
        return min(_low_width(args[1], widths), _low_width(args[2], widths))
    if op == "not" and len(args) == 1:
        return 1
    if op == "ite":
        return max(_low_width(args[1], widths), _low_width(args[2], widths))
    return 1


def _mul_shift_add(a, b, n) -> str:
    """Inline `mul_shift_add a b n` (bit-serial shift-and-add)."""
    out = "KConst 0"
    for i in range(n):
        term = (f'KBinop "and" (KBinop "lsl" ({a}) (KConst {i})) '
                f'(KBinop "sub" (KConst 0) (KBinop "lsr" ({b}) (KConst {i})))')
        out = f'KBinop "add" ({out}) ({term})'
    return out


def _low_expr(expr, regs, inputs, widths) -> str:
    """Render an ISIR action-expression as a low-level Kalyx k_expr."""
    if isinstance(expr, bool):
        return "KConst 1" if expr else "KConst 0"
    if isinstance(expr, int):
        return f"KConst {expr}"
    if isinstance(expr, str):
        expr = parse_sexpr(expr)
        if isinstance(expr, str):
            if expr in regs:
                return f'KRead "{expr}"'
            if expr in inputs:
                return f'KInput "{expr}"'
            raise ValueError(f"unknown symbol for kalyx: {expr}")
    op, args = expr[0], expr[1:]
    if op == "read" and args:
        name = args[0]
        if name in regs:
            return f'KRead "{name}"'
        if name in inputs:
            return f'KInput "{name}"'
        raise ValueError(f"unknown read target for kalyx: {name}")
    if op == "var" and args:
        return f'KVar "{args[0]}"'
    if op == "const":
        return f"KConst {int(args[0])}"
    if op in _BINOP_MAP:
        return (f'KBinop "{_BINOP_MAP[op]}" '
                f'({_low_expr(args[0], regs, inputs, widths)}) '
                f'({_low_expr(args[1], regs, inputs, widths)})')
    if op == "mul":
        a = _low_expr(args[0], regs, inputs, widths)
        b = _low_expr(args[1], regs, inputs, widths)
        wa = _low_width(args[0], widths)
        wb = _low_width(args[1], widths)
        w = max(wa, wb)
        return _mul_shift_add(a, b, w)
    if op == "mul_full":
        # Widening product: result width is wa + wb (matches the ISIR evaluator
        # and smt_encode._term_width).  Fail closed if it does not fit the
        # design's flat width rather than emitting a truncated product.
        a = _low_expr(args[0], regs, inputs, widths)
        b = _low_expr(args[1], regs, inputs, widths)
        wa = _low_width(args[0], widths)
        wb = _low_width(args[1], widths)
        w = wa + wb
        k_width = max(widths.values()) if widths else 1
        if w > k_width:
            raise ValueError(
                f"mul_full result width {w} exceeds the design width {k_width}")
        return _mul_shift_add(a, b, w)
    if op == "slice":
        # literal slice (slice value hi lo): extract bits [lo, hi] via
        # (value >> lo) & mask.  Non-literal bounds fail closed.
        hi, lo = args[1], args[2]
        if not (isinstance(hi, int) and isinstance(lo, int)):
            raise ValueError(f"non-literal slice bounds for kalyx: {hi!r}, {lo!r}")
        if hi < lo:
            raise ValueError(f"invalid slice bounds for kalyx: hi={hi} < lo={lo}")
        value = _low_expr(args[0], regs, inputs, widths)
        mask = (1 << (hi - lo + 1)) - 1
        return (f'KBinop "and" (KBinop "lsr" ({value}) (KConst {lo})) '
                f'(KConst {mask})')
    if op == "concat" and len(args) >= 2:
        # (concat high low low_width) == (high << low_width) | (low & mask).
        hi = _low_expr(args[0], regs, inputs, widths)
        lo = _low_expr(args[1], regs, inputs, widths)
        lw = (int(args[2]) if len(args) >= 3 and isinstance(args[2], int)
              else _low_width(args[1], widths))
        mask = (1 << lw) - 1
        return (f'KBinop "or" (KBinop "lsl" ({hi}) (KConst {lw})) '
                f'(KBinop "and" ({lo}) (KConst {mask}))')
    if op in ("div", "mod"):
        # power-of-two div/mod only: div a 2^k -> a >> k, mod a 2^k -> a & (2^k-1).
        d = args[1]
        if not isinstance(d, int):
            raise ValueError(f"non-constant {op} divisor for kalyx: {d!r}")
        if d <= 0 or (d & (d - 1)) != 0:
            raise ValueError(f"non-power-of-two {op} divisor for kalyx: {d}")
        k = d.bit_length() - 1
        value = _low_expr(args[0], regs, inputs, widths)
        if op == "div":
            return f'KBinop "lsr" ({value}) (KConst {k})'
        return f'KBinop "and" ({value}) (KConst {d - 1})'
    if op in ("min", "max", "clamp"):
        # unsigned min/max (and the 3-arg clamp the inliner emits for the
        # min/max builtins): select a when a <=/>= b, else b.  Reuse the ite
        # mask/select form.
        if op == "clamp":
            mode, a, b = args[0], args[1], args[2]
        else:
            mode, a, b = op, args[0], args[1]
        a_expr = _low_expr(a, regs, inputs, widths)
        b_expr = _low_expr(b, regs, inputs, widths)
        cmp_op = "le" if mode == "min" else "ge"
        c = f'KBinop "{cmp_op}" ({a_expr}) ({b_expr})'
        mask = f'KSext 1 ({c})'
        return (f'KBinop "or" (KBinop "and" ({a_expr}) ({mask})) '
                f'(KBinop "and" ({b_expr}) (KUnop "not" ({mask})))')
    if op == "not" and len(args) == 1:
        # ISIR `not` is boolean (evaluator: `not a` -> 0/1); Kalyx's KUnop "not"
        # is a width-wide bitwise complement, so lower as `eq x 0` (1 iff x == 0).
        return (f'KBinop "eq" ({_low_expr(args[0], regs, inputs, widths)}) '
                f'(KConst 0)')
    if op == "ite":
        c = _low_expr(args[0], regs, inputs, widths)
        t = _low_expr(args[1], regs, inputs, widths)
        f = _low_expr(args[2], regs, inputs, widths)
        # Replicate the 1-bit condition to the full width via sign-extension,
        # then select: (t & mask) | (f & ~mask).
        mask = f'KSext 1 ({c})'
        return (f'KBinop "or" (KBinop "and" ({t}) ({mask})) '
                f'(KBinop "and" ({f}) (KUnop "not" ({mask})))')
    raise ValueError(f"unsupported op for kalyx (low-level): {op}")


def _snapshot_reads(expr, regs):
    """Rewrite `(read r)` to `(var "snap_r")` for registers (pre-state snapshot)."""
    if isinstance(expr, str):
        return expr
    if not isinstance(expr, list) or not expr:
        return expr
    op, args = expr[0], expr[1:]
    if op == "read" and args and args[0] in regs:
        return ["var", "snap_" + args[0]]
    return [op] + [_snapshot_reads(a, regs) for a in args]


def _low_action(action, regs, inputs, widths, functions=None, snapshot=None) -> str:
    import re
    m = re.match(r"\(write\s+(\w+)\s+(.+)\)\s*$", action.strip())
    if not m:
        raise ValueError(f"non-write action {action!r}")
    reg, expr = m.group(1), m.group(2)
    e = parse_sexpr(expr)
    if functions:
        from isir.verification.sat_gate.function_inliner import inline_functions
        e = inline_functions(e, functions)
    if snapshot:
        e = _snapshot_reads(e, snapshot)
    return f'KWrite "{reg}" ({_low_expr(e, regs, inputs, widths)})'


def _low_rule(rule, regs, inputs, widths, functions=None, snapshot=None) -> str:
    """A single-rule low-level k_body (KWrite/KSeq under an optional KIf)."""
    acts = [_low_action(a, regs, inputs, widths, functions, snapshot)
            for a in getattr(rule, "actions", []) or []]
    body = "KSkip"
    for a in acts:
        body = a if body == "KSkip" else f"KSeq ({body}) ({a})"
    cond = getattr(rule, "condition", None)
    if cond and cond != "true":
        c = parse_sexpr(cond)
        if functions:
            from isir.verification.sat_gate.function_inliner import inline_functions
            c = inline_functions(c, functions)
        if snapshot:
            c = _snapshot_reads(c, snapshot)
        return f"KIf ({_low_expr(c, regs, inputs, widths)}) ({body}) KSkip"
    return body


def _low_body_multi(spec_module, regs, inputs, widths, functions) -> str:
    """Multi-rule parallel-schedule body: snapshot every register to a local
    wire, then emit rules in priority order so the last writer wins."""
    from isir.utils.rule_order import ordered_rules
    rules = ordered_rules(spec_module)
    if len(rules) == 1:
        return _low_rule(rules[0], regs, inputs, widths, functions)
    parts = [f'KAssign "snap_{r}" (KRead "{r}")' for r in sorted(regs)]
    for rule in rules:
        parts.append(_low_rule(rule, regs, inputs, widths, functions,
                               snapshot=set(regs)))
    body = "KSkip"
    for a in parts:
        body = a if body == "KSkip" else f"KSeq ({body}) ({a})"
    return body


def kalyx_supported(spec_module) -> Optional[str]:
    """None when the design fits kalyx's subset, else the rejection reason."""
    if len(getattr(spec_module, "rule_ops", []) or []) == 0:
        return "kalyx k_design needs at least one rule"
    regs = _reg_names(spec_module)
    widths = _widths(spec_module)
    inputs = {n for n, _ in _inputs(spec_module)}
    all_widths = dict(widths)
    all_widths.update({n: w for n, w in _inputs(spec_module)})
    # Inline non-recursive function calls (e.g. `gelu`, `square`) and the
    # arithmetic builtins (`min`/`max` -> `clamp`) before the low-level render.
    from isir.verification.sat_gate.function_inliner import functions_of, inline_functions
    fns = functions_of(spec_module)
    if inputs:
        # Input-bearing (low-level) path: validate the full multi-rule body
        # (parallel schedule via pre-state snapshots, last writer wins).
        try:
            _low_body_multi(spec_module, regs, inputs, all_widths, fns)
        except ValueError as e:
            return str(e)
        except Exception:
            return "cannot build multi-rule low-level body"
        return None
    # Input-less (DSL) path: still exactly one rule.
    if len(getattr(spec_module, "rule_ops", []) or []) != 1:
        return "kalyx k_design has a single k_action body (exactly one rule per design)"
    for rule in getattr(spec_module, "rule_ops", []) or []:
        cond = getattr(rule, "condition", None)
        if cond and cond != "true":
            try:
                _dsl(inline_functions(parse_sexpr(cond), fns), regs, widths)
            except ValueError as e:
                return str(e)
            except Exception:
                return f"cannot parse condition {cond!r}"
        for action in getattr(rule, "actions", []) or []:
            try:
                _dsl(inline_functions(_write_value(action), fns), regs, widths)
            except ValueError as e:
                return str(e)
            except Exception:
                return f"cannot parse action {action!r}"
    return None


def _reg_names(spec_module):
    return {getattr(r, "state_name", None) for r in getattr(spec_module, "state_ops", []) or []} - {None}


def _widths(spec_module):
    return {getattr(r, "state_name", None): _bits_of(getattr(r, "data_type", ""))
            for r in getattr(spec_module, "state_ops", []) or []
            if getattr(r, "state_name", None)}


def _bits_of(data_type: str) -> int:
    import re
    m = re.search(r"bits<(\d+)>", data_type or "")
    return int(m.group(1)) if m else 1


def _write_value(action: str):
    import re
    m = re.match(r"\(write\s+(\w+)\s+(.+)\)\s*$", action.strip())
    return parse_sexpr(m.group(2)) if m else None


def _regs_cons(regs) -> str:
    """`(cons "r1" (cons "r2" nil))` for the design's register name list."""
    out = "nil"
    for n in reversed(regs):
        out = f'(cons "{n}" {out})'
    return out


def _init_nat(_st) -> int:
    """The register's initial value as a nat (bool True -> 1, False -> 0)."""
    v = getattr(_st, "initial", None)
    if v is None:
        return 0
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s in ("", "0", "false", "False"):
            return 0
        if s in ("true", "True"):
            return 1
        try:
            return int(s)
        except ValueError:
            return 0
    return 0


def _k_init_expr(spec_module) -> str:
    """`(fun n => …)` mapping each register name to its initial value."""
    states = {getattr(s, "state_name", ""): _init_nat(s)
              for s in (getattr(spec_module, "state_ops", []) or [])
              if getattr(s, "state_name", "")}
    nonzero = {r: v for r, v in states.items() if v != 0}
    if not nonzero:
        return "(fun _ => 0)"
    out = "0"
    for r, v in reversed(sorted(nonzero.items())):
        out = f'(if String.eqb n "{r}" then {v} else {out})'
    return f"(fun n => {out})"


def generate(spec_module) -> str:
    """The kalyx design .v for `spec_module` (designs/ shape)."""
    name = getattr(spec_module, "name", "isir_design")
    regs = sorted(_reg_names(spec_module))
    widths = _widths(spec_module)
    inputs = _inputs(spec_module)
    if inputs:
        return _generate_low_level(spec_module, name, regs, widths, inputs)
    if len(getattr(spec_module, "rule_ops", []) or []) != 1:
        raise ValueError("kalyx supports exactly one rule per k_design")
    sname = lambda n: _sname(n)  # noqa: E731
    lines = [
        f"(* Kalyx | Design generated from ISIR '{name}' by InterScope. *)",
        "From Coq Require Import Strings.String Lists.List.",
        "From Koika Require Import Frontend Interop.",
        "From Kalyx Require Import KalyxCore KalyxSource KalyxDesugar.",
        "Open Scope string_scope.",
        "",
        f"Inductive {name}_reg_t := {' | '.join(sname(n) for n in regs)}.",
        f"Definition {name}_Rf (r : {name}_reg_t) : type :=",
        f"  match r with {' | '.join(f'{sname(n)} => bits_t {widths[n]}' for n in regs)} end.",
        f"Inductive {name}_rule_name_t := {' | '.join('W' + sname(n) for n in _rule_names(spec_module))}.",
        "",
        f"Definition {name}_urules (rl : {name}_rule_name_t) : uaction {name}_reg_t empty_ext_fn_t :=",
        f"  match rl with",
    ]
    for rule in getattr(spec_module, "rule_ops", []) or []:
        rule_name = getattr(rule, "rule_name", "r")
        actions = " ; ".join(_dsl_action(a, regs, widths) for a in getattr(rule, "actions", []) or [])
        cond = getattr(rule, "condition", None)
        if cond and cond != "true":
            body = f"if {_dsl(parse_sexpr(cond), regs, widths)} then ({actions}) else skip"
        else:
            body = actions
        lines.append(f"  | W{sname(rule_name)} => {{{{ {body} }}}}")
    lines += [
        "  end.",
        "",
        f"Definition {name}_rules := tc_rules {name}_Rf empty_Sigma {name}_urules.",
        "",
        f"Definition {name}_reg_name (r : {name}_reg_t) : string :=",
        f"  match r with {' | '.join(f'{sname(n)} => "{n}"' for n in regs)} end.",
        "",
        f"Definition {name} : k_design :=",
        f"  {{| k_name := \"{name}\"; k_inputs := nil; k_width := {max(widths.values()) or 1}; "
        f"k_regs := {_regs_cons(regs)}; k_init := {_k_init_expr(spec_module)};",
        f"     k_body := desugar_action {name}_Rf empty_Sigma {name}_reg_name ({name}_rules W{_sname(_rule_names(spec_module)[0])}) |}}." if _rule_names(spec_module) else
        f"     k_body := desugar_action {name}_Rf empty_Sigma {name}_reg_name (tc_rules {name}_Rf empty_Sigma (fun _ => skip)) |}}.",
    ]
    return "\n".join(lines) + "\n"


def _generate_low_level(spec_module, name, regs, widths, inputs) -> str:
    """The low-level k_design for an input-bearing design (KInput path)."""
    input_names = {n for n, _ in inputs}
    all_widths = dict(widths)
    all_widths.update({n: w for n, w in inputs})
    from isir.verification.sat_gate.function_inliner import functions_of
    fns = functions_of(spec_module)
    body = _low_body_multi(spec_module, regs, input_names, all_widths, fns)
    k_width = max(list(widths.values()) + [w for _, w in inputs]) or 1
    return "\n".join([
        f"(* Kalyx | Design generated from ISIR '{name}' by InterScope. *)",
        "From Coq Require Import Strings.String Lists.List.",
        "From Kalyx Require Import KalyxCore KalyxSource.",
        "Open Scope string_scope.",
        "",
        f"Definition {name} : k_design :=",
        f"  {{| k_name := \"{name}\"; k_inputs := {_inputs_cons(inputs)}; "
        f"k_width := {k_width}; k_regs := {_regs_cons(regs)}; "
        f"k_init := {_k_init_expr(spec_module)};",
        f"     k_body := {body} |}}.",
    ]) + "\n"


def _rule_names(spec_module):
    return [getattr(r, "rule_name", f"r{i}") for i, r in enumerate(getattr(spec_module, "rule_ops", []) or [])]


def _dsl_action(action, regs, widths) -> str:
    import re
    m = re.match(r"\(write\s+(\w+)\s+(.+)\)\s*$", action.strip())
    if not m:
        raise ValueError(f"non-write action {action!r}")
    reg, expr = m.group(1), m.group(2)
    return f"write0({_sname(reg)}, {_dsl(parse_sexpr(expr), regs, widths)})"
