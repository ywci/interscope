# src/isir/lowering/write_confilicts.py
#
# Candidate write-conflict detection for ISIR rules.
# 
# ISIR's default (parallel) schedule lets every enabled rule fire in the same
# cycle.  When several rules write the same state in that cycle, the later rule
# in declaration order wins (last-writer-wins) in the direct emitter and in the
# Kōika destination merge.  These overlaps are easy to miss, so we report them
# as "write-conflict candidates".

from dataclasses import dataclass, field
from typing import Dict, List, Optional
from isir.utils.expr import parse_sexpr


@dataclass
class RuleWrite:
    rule: str
    condition: str
    action: str


@dataclass
class WriteConflict:
    state: str
    writes: List[RuleWrite] = field(default_factory=list)


def _write_dest(action: str) -> Optional[str]:
    """Destination state of a write/mem_write action text (None otherwise)."""
    try:
        a = parse_sexpr(action)
    except Exception:
        return None
    if isinstance(a, list) and a:
        if a[0] == "write" and len(a) == 3 and isinstance(a[1], str):
            return a[1]
        if a[0] == "mem_write" and len(a) == 4 and isinstance(a[1], str):
            return a[1]
    return None


def write_conflicts(spec_module) -> List[WriteConflict]:
    """States written by more than one rule (candidate simultaneous conflicts)."""
    by_state: Dict[str, List[RuleWrite]] = {}
    for rule in getattr(spec_module, "rule_ops", []) or []:
        for action in getattr(rule, "actions", []) or []:
            dest = _write_dest(action)
            if dest is None:
                continue
            by_state.setdefault(dest, []).append(RuleWrite(
                rule=rule.rule_name,
                condition=getattr(rule, "condition", None) or "true",
                action=str(action).strip()))
    out: List[WriteConflict] = []
    for state, writes in by_state.items():
        if len({w.rule for w in writes}) > 1:
            out.append(WriteConflict(state=state, writes=writes))
    return out


def format_write_conflicts(conflicts: List[WriteConflict]) -> List[str]:
    """Human-readable lines for a 'write-conflict candidates' section."""
    lines: List[str] = []
    for c in conflicts:
        lines.append(f"  state '{c.state}' is written by {len({w.rule for w in c.writes})} rules:")
        for w in c.writes:
            lines.append(f"    - {w.rule}: condition {w.condition} | action {w.action}")
    return lines
