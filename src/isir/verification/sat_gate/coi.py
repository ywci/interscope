# src/isir/verification/sat_gate/coi.py
#
# Cone-of-influence slicing for the SAT gate: properties only depend on the
# registers in their (transitively closed) support, so the transition relation
# can be sliced to that support.  Equal slices share compiled artefacts, which
# turns per-property recomputation into incremental reuse.

from typing import Dict, FrozenSet, Iterable, Set
from isir.utils.expr import parse_sexpr


def read_names(expr) -> Set[str]:
    """Register/input names read anywhere in an S-expression."""
    if isinstance(expr, str):
        expr = parse_sexpr(expr)
    names: Set[str] = set()
    if isinstance(expr, list):
        if expr and expr[0] in ("read", "prev") and len(expr) == 2 and isinstance(expr[1], str):
            names.add(expr[1])
        for child in expr[1:]:
            names |= read_names(child)
    elif isinstance(expr, str):
        names.add(expr)
    return names


def compute_support(operand, transitions: Dict[str, str],
                    memories: Dict[str, "tuple[int, int]"] = None) -> FrozenSet[str]:
    """The transitively closed support of `operand` over the register
    transition equations: every register the operand's value can depend on."""
    memories = memories or {}
    support: Set[str] = set(read_names(operand))
    frontier = set(support)
    while frontier:
        nxt: Set[str] = set()
        for reg in frontier:
            if reg in transitions:
                nxt |= read_names(transitions[reg])
        nxt -= support
        support |= nxt
        frontier = nxt
    # Memory transitions conservatively widen the cone: an operand reading a
    # memory can depend on every register the memory writes read.
    for m in memories:
        for key in (f"@{m}", m):
            mem_expr = transitions.get(key)
            if mem_expr:
                support |= read_names(mem_expr)
    return frozenset(support)


def slice_transitions(transitions: Dict[str, str],
                      support: Iterable[str]) -> Dict[str, str]:
    """The transition equations for the support registers only.  Unreferenced
    registers cannot reach the operand, so the slice is observationally
    equivalent for every query about the operand."""
    support = set(support)
    return {reg: expr for reg, expr in transitions.items() if reg in support}
