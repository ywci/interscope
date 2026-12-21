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
        return f"({_dsl(args[0], regs, widths)} && {_dsl(args[1], regs, widths)})"
    if op == "or":
        return f"({_dsl(args[0], regs, widths)} || {_dsl(args[1], regs, widths)})"
    if op == "xor":
        return f"({_dsl(args[0], regs, widths)} ^ {_dsl(args[1], regs, widths)})"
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


def kalyx_supported(spec_module) -> Optional[str]:
    """None when the design fits kalyx's subset, else the rejection reason."""
    if getattr(spec_module, "inputs", None):
        return "kalyx k_design has no inputs (input-bearing designs unsupported)"
    # Kalyx's Calyx emission has no initial-value term (k_init is only in the
    # Coq semantics), so the compiled RTL starts at zero.  Fail closed on a
    # declared non-zero initial value instead of emitting a divergent design.
    for _st in getattr(spec_module, "state_ops", []) or []:
        _v = getattr(_st, "initial", None)
        if _v is None or isinstance(_v, str) and _v in ("", "0", "false"):
            continue
        try:
            _iv = int(bool(_v)) if isinstance(_v, bool) else int(_v)
        except (TypeError, ValueError):
            _iv = 0
        if _iv != 0:
            return (f"kalyx k_design is zero-initialised only "
                    f"(state '{getattr(_st, 'state_name', '?')}' initial={_v!r})")
    if len(getattr(spec_module, "rule_ops", []) or []) != 1:
        return "kalyx k_design has a single k_action body (exactly one rule per design)"
    regs = _reg_names(spec_module)
    widths = _widths(spec_module)
    for rule in getattr(spec_module, "rule_ops", []) or []:
        cond = getattr(rule, "condition", None)
        if cond and cond != "true":
            try:
                _dsl(parse_sexpr(cond), regs, widths)
            except ValueError as e:
                return str(e)
            except Exception:
                return f"cannot parse condition {cond!r}"
        for action in getattr(rule, "actions", []) or []:
            try:
                _dsl(_write_value(action), regs, widths)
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


def generate(spec_module) -> str:
    """The kalyx design .v for `spec_module` (designs/ shape)."""
    if len(getattr(spec_module, "rule_ops", []) or []) != 1:
        raise ValueError("kalyx supports exactly one rule per k_design")
    name = getattr(spec_module, "name", "isir_design")
    regs = sorted(_reg_names(spec_module))
    widths = _widths(spec_module)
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
        f"  {{| k_name := \"{name}\"; k_width := {max(widths.values()) or 1}; "
        f"k_regs := {_regs_cons(regs)}; k_init := (fun _ => 0);",
        f"     k_body := desugar_action {name}_Rf empty_Sigma {name}_reg_name ({name}_rules W{_sname(_rule_names(spec_module)[0])}) |}}." if _rule_names(spec_module) else
        f"     k_body := desugar_action {name}_Rf empty_Sigma {name}_reg_name (tc_rules {name}_Rf empty_Sigma (fun _ => skip)) |}}.",
    ]
    return "\n".join(lines) + "\n"


def _rule_names(spec_module):
    return [getattr(r, "rule_name", f"r{i}") for i, r in enumerate(getattr(spec_module, "rule_ops", []) or [])]


def _dsl_action(action, regs, widths) -> str:
    import re
    m = re.match(r"\(write\s+(\w+)\s+(.+)\)\s*$", action.strip())
    if not m:
        raise ValueError(f"non-write action {action!r}")
    reg, expr = m.group(1), m.group(2)
    return f"write0({_sname(reg)}, {_dsl(parse_sexpr(expr), regs, widths)})"
