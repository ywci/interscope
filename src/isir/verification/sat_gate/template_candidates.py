# src/isir/verification/sat_gate/template_candidates.py
#
# Deterministic Houdini candidate templates.
#
# Two atom families:
#   * pairwise signal implications ``(implies (read a) (read b))`` over 1-bit
#     state signals (widths-filtered);
#   * guard-literal bounds ``(le (read s) K)`` for every literal K occurring in
#     the transitions.
#
# ``propose_template_candidates`` returns the first candidate (an atom, or a
# conjunction of two atoms) for which ``target AND candidate`` is inductive.
# The candidate is verified by the SMT oracle before it is returned; the caller
# still runs Houdini elimination + T3 certification.
#
# Callers should COI-slice first (compute_support / slice_transitions): the
# large memory-heavy designs slice to ~5 transitions / 30 atoms.

from __future__ import annotations

import itertools
import re
from typing import Callable, List, Optional


def template_atoms(transitions, widths=None) -> List[str]:
    """The candidate atom pool for a (slice of a) design."""
    sigs = list(transitions)
    if widths:
        bool_sigs = [s for s in sigs if widths.get(s, 1) == 1]
    else:
        bool_sigs = sigs
    out = [f"(implies (read {a}) (read {b}))"
           for a in bool_sigs for b in bool_sigs if a != b]
    lits = sorted({int(x) for tr in transitions.values()
                   for x in re.findall(r"\b\d+\b", tr)})
    out += [f"(le (read {s}) {K})" for s in sigs for K in lits]
    return out


def propose_template_candidates(target: str, transitions,
                                widths: Optional[dict] = None,
                                verifier: Optional[Callable[[str], bool]] = None,
                                try_pairs: bool = True) -> List[str]:
    """Return a certified strengthening candidate for ``target`` (or []).

    ``verifier(candidate)`` defaults to the SMT oracle
    ``solve_smt_ind_step(target AND candidate) == unsat``.
    """
    if verifier is None:
        from isir.verification.sat_gate.smt_encode import solve_smt_ind_step

        def verifier(c: str) -> bool:
            try:
                return solve_smt_ind_step(
                    f"(and {target} {c})", transitions, widths) == "unsat"
            except Exception:  # noqa: BLE001
                return False

    atoms = template_atoms(transitions, widths)
    for a in atoms:
        if verifier(a):
            return [a]
    if try_pairs:
        for a, b in itertools.combinations(atoms, 2):
            if verifier(f"(and {a} {b})"):
                return [f"(and {a} {b})"]
    return []


def ring_buffer_candidates(inv, transitions, widths, memories):
    """Ring-buffer contiguity candidates for 1-bit memories.

    Heuristic: for a 1-bit memory m (depth D = 2**aw) referenced by the
    invariant, pair it with index registers h,t (width aw, from the register
    transitions) and a count register c (width aw+1), and propose

      contiguity:  mem_read(m,i) == ((i - h) mod D) < c
      tail:        t == (h + c) mod D
      count:       c <= D

    conjoined.  Verified against the memory-aware SMT/CNF oracle by the caller.
    """
    from typing import List

    from isir.verification.sat_gate.coi import read_names

    names = read_names(inv) if inv is not None else set()
    out: List[str] = []
    for m, (ew, aw) in (memories or {}).items():
        if ew != 1 or aw > 6:
            continue
        if m not in names:
            continue
        D = 1 << aw
        hs = [k for k in transitions if widths.get(k) == aw]
        cs = [k for k in transitions if widths.get(k) == aw + 1]
        for h in hs:
            for t in hs:
                if t == h:
                    continue
                for c in cs:
                    contig = "(and " + " ".join(
                        f"(eq (mem_read {m} {i}) (ite (lt (mod (sub {i} (read {h})) {D}) (read {c})) 1 0))"
                        for i in range(D)) + ")"
                    cand = (f"(and {contig} "
                            f"(eq (read {t}) (mod (add (read {h}) (read {c})) {D})) "
                            f"(le (read {c}) {D}))")
                    out.append(cand)
    return out


def strengthening_candidates(inv, memories=None):
    """Weakening strengthenings for an ``always`` implication.

    For ``(implies A C)`` where A is a conjunction: dropping conjuncts of A
    gives a STRONGER invariant (A' ⇒ C with A ⇒ A') that still entails the
    target.  Yields "drop all conjuncts mentioning memory m" candidates first,
    then single-conjunct drops.  Caller verifies inductiveness (SMT/CNF).
    """
    from typing import List

    from isir.utils.expr import parse_sexpr
    from isir.verification.sat_gate.coi import read_names
    from isir.verification.sat_gate.function_inliner import sexpr_to_string

    if isinstance(inv, str):
        inv = parse_sexpr(inv)
    if not (isinstance(inv, list) and len(inv) == 3 and inv[0] == "implies"):
        return []
    ant, con = inv[1], inv[2]

    def _flat(x):
        if isinstance(x, list) and x and x[0] == "and":
            out = []
            for y in x[1:]:
                out += _flat(y)
            return out
        return [x]

    conjs = _flat(ant)
    n = len(conjs)
    out: List[str] = []
    seen = set()

    def _emit(keep):
        if not keep:
            return
        expr = ["implies", keep[0] if len(keep) == 1 else ["and"] + list(keep), con]
        s = sexpr_to_string(expr)
        if s not in seen:
            seen.add(s)
            out.append(s)

    names_by_conj = [read_names(c) for c in conjs]
    for m in (memories or {}):
        keep = [c for c, nm in zip(conjs, names_by_conj) if m not in nm]
        if 0 < len(keep) < n:
            _emit(keep)
    for i in range(n):
        _emit(conjs[:i] + conjs[i + 1:])
    return out


def ownership_exists_dual_candidates(inv, memories, widths):
    """Ownership "exists-dual" (V1) candidate for the holder<->line bijection.

    For an implication whose antecedent asserts ``holder h matches line i``
    (``htag[h]=dtag[i]`` and ``hset[h]=slice(i,hi,lo)``) with a valid+reserved
    conclusion, emit the backward/existential dual

        hvalid[h]=1  ->  OR_k (dvalid[way_k]=1 & dtag[way_k]=htag[h] & dresv[way_k]=1)

    where ``way_k = hset[h] * 2**lo + k``.  This is the missing half of the
    ``dresv <-> holder`` bijection and closes
    ``axi_llc_evict_ownership.held_dirty_line_is_reserved`` (with the other
    invariants as strengthening).  Caller verifies inductiveness.
    """
    from isir.utils.expr import parse_sexpr
    from isir.verification.sat_gate.function_inliner import sexpr_to_string

    if isinstance(inv, str):
        inv = parse_sexpr(inv)
    if not (isinstance(inv, list) and len(inv) == 3 and inv[0] == "implies"):
        return []
    ant, con = inv[1], inv[2]

    def flat(x):
        if isinstance(x, list) and x and x[0] == "and":
            out = []
            for y in x[1:]:
                out += flat(y)
            return out
        return [x]

    holder = line = None
    htag = dtag = hset = hvalid = dvalid = con_mem = None
    set_lo = None
    for a in flat(ant):
        if not (isinstance(a, list) and len(a) == 3 and a[0] == "eq"):
            continue
        lhs, rhs = a[1], a[2]
        lmr = isinstance(lhs, list) and lhs and lhs[0] == "mem_read"
        rmr = isinstance(rhs, list) and rhs and rhs[0] == "mem_read"
        if lmr and isinstance(rhs, int) and rhs == 1:          # valid flag
            if lhs[1] == "hvalid":
                hvalid, holder = "hvalid", lhs[2]
            elif lhs[1] == "dvalid":
                dvalid, line = "dvalid", lhs[2]
        if lmr and rmr:                                          # tag match
            if lhs[1] == "htag" and rhs[1] == "dtag":
                htag, dtag = "htag", "dtag"
                holder, line = holder or lhs[2], line or rhs[2]
            elif rhs[1] == "htag" and lhs[1] == "dtag":
                htag, dtag = "htag", "dtag"
                holder, line = holder or rhs[2], line or lhs[2]
        if lmr and isinstance(rhs, list) and rhs and rhs[0] == "slice" and lhs[1] == "hset":
            hset = "hset"
            holder, line = holder or lhs[2], line or rhs[1]
            set_lo = int(rhs[3])
        if rmr and isinstance(lhs, list) and lhs and lhs[0] == "slice" and rhs[1] == "hset":
            hset = "hset"
            holder, line = holder or rhs[2], line or lhs[1]
            set_lo = int(lhs[3])
    if (isinstance(con, list) and len(con) == 3 and con[0] == "eq"
            and isinstance(con[1], list) and con[1] and con[1][0] == "mem_read"):
        con_mem = con[1][1]

    if not (hvalid and htag and dtag and hset and dvalid and con_mem
            and holder is not None and line is not None and set_lo is not None):
        return []

    nway = 1 << set_lo
    ways = []
    for k in range(nway):
        w = ["add", ["mul", ["mem_read", hset, holder], nway], k]
        ways.append(["and",
                     ["eq", ["mem_read", dvalid, w], 1],
                     ["eq", ["mem_read", dtag, w], ["mem_read", htag, holder]],
                     ["eq", ["mem_read", con_mem, w], 1]])
    dual = ["implies", ["eq", ["mem_read", hvalid, holder], 1], ["or"] + ways]
    return [sexpr_to_string(dual)]
