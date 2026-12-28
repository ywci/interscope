# src/isir/verification/sat_gate/drat.py
#
# Minimal independent DRAT proof checker (RUP + RAT), used to certify UNSAT at
# T3 without depending on an external drat-trim. This is the checker the
# certificate points at; it is deliberately simple and auditable.

from typing import Iterable, List, Sequence, Set


def _unit_propagation_conflict(clauses: Sequence[Sequence[int]],
                               units: Sequence[int]) -> bool:
    """True iff unit propagation from ``units`` derives the empty clause."""
    assign = {abs(u): (u > 0) for u in units}
    changed = True
    while changed:
        changed = False
        for c in clauses:
            sat = False
            unassigned: List[int] = []
            for lit in c:
                v = assign.get(abs(lit))
                if v is None:
                    unassigned.append(lit)
                elif v == (lit > 0):
                    sat = True
                    break
            if sat:
                continue
            if not unassigned:
                return True  # conflict
            if len(unassigned) == 1:
                lit = unassigned[0]
                assign[abs(lit)] = lit > 0
                changed = True
    return False


def _check_rup(clauses: Sequence[Sequence[int]], clause: Sequence[int]) -> bool:
    # RUP: unit propagation from ¬clause reaches a conflict.
    return _unit_propagation_conflict(clauses, [-l for l in clause])


def _check_rat(clauses: Sequence[Sequence[int]], clause: Sequence[int]) -> bool:
    # RAT: for some pivot literal l, every clause D containing ¬l has
    # (C ∪ D \ {¬l}) as a RUP.
    for pivot in clause:
        ok = True
        for d in clauses:
            if -pivot not in d:
                continue
            resolvent = list(set(clause) | (set(d) - {-pivot}))
            if not _check_rup(clauses, resolvent):
                ok = False
                break
        if ok:
            return True
    return False


def check_drat(formula: Sequence[Sequence[int]],
               proof_lines: Iterable[str]) -> bool:
    """Check a DRAT proof; True iff it derives the empty clause.

    ``proof_lines`` are DIMACS-style lines: ``<lits> 0`` (add) or
    ``d <lits> 0`` (delete).  Each added non-empty clause must be a RUP or RAT
    w.r.t. the current clause database.
    """
    clauses: List[List[int]] = []
    alive: List[bool] = []
    watches: dict = {}
    units: List[int] = []
    key_ids: dict = {}
    val: dict = {}
    trail: List[int] = []

    def lit_value(lit: int) -> int:
        v = val.get(abs(lit), 0)
        return v if lit > 0 else -v

    def assign(lit: int) -> bool:
        """Set ``lit`` TRUE.  False on conflict (var already set opposite)."""
        v = abs(lit)
        s = 1 if lit > 0 else -1
        cur = val.get(v, 0)
        if cur == 0:
            val[v] = s
            trail.append(lit)
            return True
        return cur == s

    def reset() -> None:
        for lit in trail:
            val.pop(abs(lit), None)
        trail.clear()

    root_valid = False
    root_conflict = False
    reason: dict = {}
    reason_used: set = set()

    def _undo(base: int) -> None:
        for lit in trail[base:]:
            v = abs(lit)
            val.pop(v, None)
            r = reason.pop(v, None)
            if r is not None:
                reason_used.discard(r)
        del trail[base:]

    def ensure_root() -> None:
        nonlocal root_valid, root_conflict
        reset()
        reason.clear()
        reason_used.clear()
        root_conflict = False
        for ci in units:
            if not alive[ci]:
                continue
            _ul = clauses[ci][0]
            if not assign(_ul):
                root_conflict = True
                break
            reason[abs(_ul)] = ci
            reason_used.add(ci)
        if not root_conflict:
            q = 0
            while q < len(trail):
                p = trail[q]
                q += 1
                if propagate(p):
                    root_conflict = True
                    break
        root_valid = True

    def extend_root(c: List[int], ci: int) -> None:
        """After adding clause c (clause id ci), extend the root closure."""
        nonlocal root_conflict
        if not root_valid or root_conflict:
            return
        sat = False
        unassigned: List[int] = []
        for lit in c:
            v = lit_value(lit)
            if v == 1:
                sat = True
                break
            if v == 0:
                unassigned.append(lit)
        if sat:
            return
        if not unassigned:
            root_conflict = True
            return
        if len(unassigned) == 1:
            q = len(trail)
            if not assign(unassigned[0]):
                root_conflict = True
                return
            reason[abs(unassigned[0])] = ci
            reason_used.add(ci)
            while q < len(trail):
                p = trail[q]
                q += 1
                if propagate(p):
                    root_conflict = True
                    return

    def propagate(p: int) -> bool:
        """Propagate from the newly-true literal ``p``; True on conflict."""
        ws = watches.get(-p)
        if not ws:
            return False
        i = 0
        while i < len(ws):
            ci = ws[i]
            if not alive[ci]:
                ws[i] = ws[-1]
                ws.pop()
                continue
            c = clauses[ci]
            if c[0] == -p:
                c[0], c[1] = c[1], c[0]
            if lit_value(c[0]) == 1:
                i += 1
                continue
            replaced = False
            for k in range(2, len(c)):
                if lit_value(c[k]) != -1:
                    c[1], c[k] = c[k], c[1]
                    watches.setdefault(c[1], []).append(ci)
                    ws[i] = ws[-1]
                    ws.pop()
                    replaced = True
                    break
            if replaced:
                continue
            if lit_value(c[0]) == -1:
                return True
            if not assign(c[0]):
                return True
            reason[abs(c[0])] = ci
            reason_used.add(ci)
            i += 1
        return False

    def rup(c: List[int]) -> bool:
        """RUP: assume ¬c, unit-propagate; True iff a conflict is reached."""
        if not root_valid:
            ensure_root()
        if root_conflict:
            return True
        base = len(trail)
        for lit in c:
            if not assign(-lit):
                _undo(base)
                return True
        q = base
        while q < len(trail):
            p = trail[q]
            q += 1
            if propagate(p):
                _undo(base)
                return True
        _undo(base)
        return False

    def add_clause(c: List[int]) -> int:
        ci = len(clauses)
        clauses.append(c)
        alive.append(True)
        key_ids.setdefault(frozenset(c), []).append(ci)
        if len(c) >= 2:
            watches.setdefault(c[0], []).append(ci)
            watches.setdefault(c[1], []).append(ci)
        elif len(c) == 1:
            units.append(ci)
        return ci

    for c in formula:
        add_clause(list(c))

    for line in proof_lines:
        line = line.strip()
        if not line:
            continue
        toks = line.split()
        if toks[0] == "d":
            c = frozenset(int(t) for t in toks[1:] if t != "0")
            # DRAT deletes ONE clause occurrence.  Duplicates exist in the
            # solver's database; removing every equal clause broke proof validation.
            ids = key_ids.get(c)
            if ids:
                for k in range(len(ids) - 1, -1, -1):
                    ci = ids[k]
                    if alive[ci]:
                        alive[ci] = False
                        ids[k] = ids[-1]
                        ids.pop()
                        if ci in reason_used:
                            # the root closure derivation used this clause
                            root_valid = False
                            root_conflict = False
                            reason.clear()
                            reason_used.clear()
                        break
            continue
        c = [int(t) for t in toks if t != "0"]
        if not c:
            return rup([])
        if rup(c):
            _ci = add_clause(c)
            extend_root(c, _ci)
            continue
        # RAT fallback (rare): the simple definitional check over alive clauses
        db = [set(cl) for i, cl in enumerate(clauses) if alive[i]]
        if _check_rat(db, c):
            _ci = add_clause(c)
            extend_root(c, _ci)
            continue
        return False
    return False
