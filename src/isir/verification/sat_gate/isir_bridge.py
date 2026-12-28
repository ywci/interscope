# src/isir/verification/sat_gate/isir_bridge.py
#
# Thin ISIR -> SAT-gating bridge: extract signal widths, the combined
# next-state transition, and the `always` invariant operand from a parsed
# SpecModule. No solver/encoder imports beyond the backend-agnostic core.

import re
from typing import Dict, List, Optional, Tuple
from isir.utils.expr import parse_sexpr


class MemShape(tuple):
    """(elem_width, addr_width) memory shape with an optional declared depth.

    Behaves like the old ``(elem_width, addr_width)`` tuple (unpack, compare,
    hash) so existing callers keep working; ``.depth`` carries the declared
    memory depth.  When ``depth < 2**addr_width`` (e.g. depth 19 with a 5-bit
    address) indices >= depth are out of range.
    """

    def __new__(cls, elem_width: int, addr_width: int, depth=None):
        obj = tuple.__new__(cls, (elem_width, addr_width))
        obj.depth = depth
        return obj


def _extract_width(data_type: str) -> Optional[int]:
    if data_type == "bool":
        return 1
    if isinstance(data_type, str):
        if data_type.startswith("bits<"):
            try:
                return int(data_type[5:-1])
            except ValueError:
                return None
        if data_type.startswith("signed<bits<"):
            try:
                return int(data_type[12:-2])
            except ValueError:
                return None
    return None


def widths_of(spec_module) -> Dict[str, int]:
    """Return signal name -> bit width for state + inputs + resets."""
    widths: Dict[str, int] = {}
    for s in getattr(spec_module, "state_ops", []) or []:
        w = _extract_width(getattr(s, "data_type", "") or "")
        if w is not None:
            widths[getattr(s, "state_name", "")] = w
    for i in getattr(spec_module, "inputs", []) or []:
        w = _extract_width(getattr(i, "data_type", "") or "")
        if w is not None:
            widths[getattr(i, "name", "")] = w
    for r in getattr(spec_module, "resets", []) or []:
        name = r.get("name") if isinstance(r, dict) else getattr(r, "name", None)
        if name:
            widths[name] = 1  # reset signals are 1-bit
    # Outputs may be referenced by port_map-wired component logic; include
    # their widths for SMT predicate encoding.
    for o in getattr(spec_module, "outputs", []) or []:
        w = _extract_width(getattr(o, "data_type", "") or "")
        if w is not None:
            widths[getattr(o, "name", "")] = w
    return widths


def _sequential_order(spec_module, rules):
    """The ordered rules for a sequential schedule, resolving pre-split
    parent names in ``rule_order`` via the splitter's ``parent:`` tags."""
    schedule = getattr(spec_module, "schedule", None) or getattr(spec_module, "schedule_op", None)
    order = getattr(schedule, "rule_order", None) if schedule is not None else None
    if not order or getattr(schedule, "kind", None) != "sequential":
        return None
    by_name = {getattr(r, "rule_name", None): r for r in rules}
    ordered = []
    for name in order:
        if name in by_name:
            ordered.append(by_name[name])
        else:
            children = [r for r in rules if f"parent:{name}" in (getattr(r, "rule_attributes", None) or [])]
            ordered.extend(sorted(children, key=lambda r: getattr(r, "rule_name", "")))
    return ordered or None


def transitions_of(spec_module) -> Dict[str, str]:
    """Return register -> combined next-state S-expression.

    Multiple rules writing the same register are merged into a nested
    ``(ite cond expr (ite … (read reg)))``, first rule wins.  Sequential
    schedules chain the rules instead: each stage's condition and write
    expressions are substituted over the previous stage's values, so the
    merged single step matches the RTL's sequential lifecycle.
    """
    from isir.utils.rule_order import ordered_rules

    rules = list(ordered_rules(spec_module))
    ordered = _sequential_order(spec_module, rules)
    if ordered is None:
        ordered = rules
        sequential = False
    else:
        sequential = True

    writes: Dict[str, List[Tuple[str, str]]] = {}
    if sequential:
        reg_names = {getattr(r, "state_name", None) for r in getattr(spec_module, "state_ops", []) or []}
        reg_names = {n for n in reg_names if n}
        for action in getattr(spec_module, "state_ops", []) or []:
            reg_names.add(getattr(action, "state_name", None))
        reg_names.discard(None)
        stage: Dict[str, str] = {reg: f"(read {reg})" for reg in reg_names}
        read_re = re.compile(r"\(read\s+(\w+)\)")
        for rule in ordered:
            cond = getattr(rule, "condition", None) or "true"
            cond_s = read_re.sub(
                lambda m: stage.get(m.group(1), m.group(0)), cond)
            updates: Dict[str, str] = {}
            for action in getattr(rule, "actions", []) or []:
                m = re.match(r"\(write\s+(\w+)\s+(.+)\)\s*$", action.strip())
                if m:
                    updates[m.group(1)] = read_re.sub(
                        lambda mm: stage.get(mm.group(1), mm.group(0)),
                        m.group(2).strip())
            for reg in stage:
                stage[reg] = f"(ite {cond_s} {updates.get(reg, stage[reg])} {stage[reg]})"
        transitions = dict(stage)
    else:
        for rule in rules:
            cond = getattr(rule, "condition", None) or "true"
            for action in getattr(rule, "actions", []) or []:
                m = re.match(r"\(write\s+(\w+)\s+(.+)\)\s*$", action.strip())
                if m:
                    reg, expr = m.group(1), m.group(2).strip()
                    writes.setdefault(reg, []).append((cond, expr))
        transitions = {}
        for reg, entries in writes.items():
            expr = f"(read {reg})"
            for cond, e in entries:
                expr = f"(ite {cond} {e} {expr})"
            transitions[reg] = expr
    return transitions


def transition_operand(spec_module, prop_name: str):
    """The raw transition-kind operand (with `prev` intact), or None."""
    prop = next((p for p in getattr(spec_module, "property_ops", []) or []
                 if getattr(p, "prop_name", None) == prop_name), None)
    if prop is None or getattr(prop, "expression", {}).get("kind") != "transition":
        return None
    raw = prop.expression.get("operand")
    try:
        return parse_sexpr(raw) if isinstance(raw, str) else raw
    except Exception:
        return None


def transition_rule_condition(spec_module, prop_name: str):
    """The scoped rule's condition for a transition property (the induction
    invariant slot), resolving pre-split parent names to the children's OR."""
    prop = next((p for p in getattr(spec_module, "property_ops", []) or []
                 if getattr(p, "prop_name", None) == prop_name), None)
    if prop is None:
        return None
    scoped = prop.expression.get("rule")
    if not scoped:
        return None
    rule = next((r for r in getattr(spec_module, "rule_ops", []) or []
                 if getattr(r, "rule_name", None) == scoped), None)
    if rule is not None:
        cond = getattr(rule, "condition", None)
        try:
            return parse_sexpr(cond) if cond and cond != "true" else None
        except Exception:
            return None
    children = [r for r in getattr(spec_module, "rule_ops", []) or []
                if re.match(rf"^{re.escape(scoped)}_(?:act_)?\d+$",
                            getattr(r, "rule_name", "") or "")]
    if not children:
        return None
    conds = []
    for c in children:
        cond = getattr(c, "condition", None)
        try:
            conds.append(parse_sexpr(cond) if cond and cond != "true" else ["const", True])
        except Exception:
            continue
    return conds[0] if len(conds) == 1 else (["or"] + conds)


def always_operand(spec_module, prop_name: str) -> Optional[str]:
    """Return the operand S-expression of an `always` property by name."""
    for p in getattr(spec_module, "property_ops", []) or []:
        expr = getattr(p, "expression", None) or {}
        pn = getattr(p, "prop_name", None) or getattr(p, "name", None)
        if pn == prop_name and expr.get("kind") == "always":
            return expr.get("operand")
    return None


def initial_values(spec_module) -> Dict[str, int]:
    """Return register -> initial value."""
    init: Dict[str, int] = {}
    for s in getattr(spec_module, "state_ops", []) or []:
        if getattr(s, "kind", "") == "register":
            init[getattr(s, "state_name", "")] = int(getattr(s, "initial", 0) or 0)
    return init


def memories_of(spec_module) -> Dict[str, "tuple[int, int]"]:
    """Return memory name -> (elem_width, addr_width)."""
    import math
    mems: Dict[str, "tuple[int, int]"] = {}
    for s in getattr(spec_module, "state_ops", []) or []:
        if getattr(s, "kind", "") != "memory":
            continue
        dt = getattr(s, "data_type", "") or ""
        if isinstance(dt, dict):
            # Structured forms:
            #   {"type": "memory", "elem": "bits<N>", "depth": D}
            #   {"elem": "bits<N>", "depth": D}
            #   {"type": "bits<N>", "depth": D}  (flat form)
            #   {"type": "bits<N>", "size": D}
            elem = dt.get("elem") or dt.get("type") or "bits<8>"
            depth = int(dt.get("depth") or dt.get("size") or 0)
            em = re.match(r"bits<(\d+)>", str(elem))
            elem_w = int(em.group(1)) if em else 8
            addr_w = max(1, (depth - 1).bit_length())
            mems[getattr(s, "state_name", "")] = MemShape(elem_w, addr_w, depth)
            continue
        sibling_depth = getattr(s, "depth", None)
        if isinstance(dt, str) and sibling_depth is not None and dt.startswith("bits<"):
            em = re.match(r"bits<(\d+)>", dt)
            elem_w = int(em.group(1)) if em else 8
            addr_w = max(1, (int(sibling_depth) - 1).bit_length())
            mems[getattr(s, "state_name", "")] = MemShape(elem_w, addr_w, int(sibling_depth))
            continue
        m = re.match(r"memory\(bits<(\d+)>,\s*(\d+)\)", dt)
        if m:
            elem_w = int(m.group(1))
            depth = int(m.group(2))
            addr_w = max(1, (depth - 1).bit_length())
            mems[getattr(s, "state_name", "")] = MemShape(elem_w, addr_w, depth)
    return mems


def memory_transitions_of(spec_module) -> Dict[str, str]:
    """Return memory name -> combined next-state S-expression over SMT arrays.

    The ``(mem_write mem idx val)`` actions become nested
    ``(ite cond (store mem idx val) …)`` chains, first rule wins.
    """
    # Group the writes of each rule PER MEMORY: several mem_writes of one rule
    # to the SAME memory must all apply (action order) -> nested store chain
    from isir.utils.rule_order import ordered_rules

    per_mem: Dict[str, List[Tuple[str, List[Tuple[str, str]]]]] = {}
    for rule in ordered_rules(spec_module):
        cond = getattr(rule, "condition", None) or "true"
        by_mem: Dict[str, List[Tuple[str, str]]] = {}
        for action in getattr(rule, "actions", []) or []:
            m = re.match(r"\(mem_write\s+(\w+)\s+(.+?)\s+(.+)\)\s*$", action.strip())
            if m:
                mem, idx, val = m.group(1), m.group(2), m.group(3)
                by_mem.setdefault(mem, []).append((idx, val))
        for mem, ws in by_mem.items():
            per_mem.setdefault(mem, []).append((cond, ws))

    out: Dict[str, str] = {}
    for mem, rules in per_mem.items():
        expr = f"(read {mem})"
        # Parallel rule composition: every enabled rule's writes apply, each
        # rule building on the accumulated result; a later rule therefore
        # overrides an earlier rule only on an ADDRESS CONFLICT.
        for cond, ws in rules:
            eff = expr
            for idx, val in ws:
                eff = f"(mem_write {eff} {idx} {val})"
            expr = f"(ite {cond} {eff} {expr})"
        out[mem] = expr
    return out
