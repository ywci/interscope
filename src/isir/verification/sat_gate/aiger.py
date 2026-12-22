# src/isir/verification/sat_gate/aiger.py
#
# Minimal binary-AIGER parser/writer, plus the ABC `fold`-equivalent
# (folding invariant constraints into the bad output with a named
# "constraint-violated" latch) done under OUR control so latch order and
# names survive.  Used by the B7 clause-mining translation.

from __future__ import annotations

from typing import Dict, List, Tuple


def _decode(data: bytes, pos: int) -> Tuple[int, int]:
    x = 0
    shift = 0
    while True:
        b = data[pos]
        pos += 1
        x |= (b & 0x7f) << shift
        shift += 7
        if not (b & 0x80):
            break
    return x, pos


def _encode(x: int) -> bytes:
    assert x >= 0, "AIGER delta must be non-negative"
    out = bytearray()
    while True:
        b = x & 0x7f
        x >>= 7
        if x:
            b |= 0x80
        out.append(b)
        if not x:
            break
    return bytes(out)


def parse(data: bytes) -> dict:
    nl = data.index(b"\n")
    h = data[:nl].split()
    assert h[0] == b"aig", h[0]
    M, I, L, O, A = map(int, h[1:6])
    rest = list(map(int, h[6:])) if len(h) > 6 else []
    B, C, J, F = (rest + [0, 0, 0, 0])[:4]
    pos = nl + 1

    def int_line():
        nonlocal pos
        e = data.index(b"\n", pos)
        v = int(data[pos:e].split()[0])
        pos = e + 1
        return v

    latch_next = [int_line() for _ in range(L)]
    outputs = [int_line() for _ in range(O)]
    bad = [int_line() for _ in range(B)]
    constraints = [int_line() for _ in range(C)]
    # justice / fairness: parse but we do not round-trip them (not used)
    justice = []
    for _ in range(J):
        n = int_line()
        justice.append([int_line() for _ in range(n)])
    fairness = [int_line() for _ in range(F)]

    ands: List[Tuple[int, int, int]] = []
    for i in range(A):
        lhs = 2 * (I + L + i + 1)
        d0, pos = _decode(data, pos)
        d1, pos = _decode(data, pos)
        rhs0 = lhs - d0
        rhs1 = rhs0 - d1          # second delta is relative to rhs0 (aiger.c)
        ands.append((lhs, rhs0, rhs1))

    # symbol table (optional)
    symbols: Dict[int, str] = {}
    tail = data[pos:]
    if tail:
        for line in tail.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2:
                try:
                    symbols[int(parts[0])] = parts[1]
                except ValueError:
                    pass
    return dict(M=M, I=I, L=L, O=O, A=A, B=B, C=C, J=J, F=F,
                latch_next=latch_next, outputs=outputs, bad=bad,
                constraints=constraints, justice=justice, fairness=fairness,
                ands=ands, symbols=symbols)


def _add_and(net: dict, r0: int, r1: int) -> int:
    """Add an AND gate; lhs = 2*(I+L+i+1) (canonical AIGER numbering).

    AIGER encodes the second child delta relative to the first, so children
    are normalised rhs0 >= rhs1.
    """
    i = len(net["ands"])
    lhs = 2 * (net["I"] + net["L"] + i + 1)
    if r0 < r1:
        r0, r1 = r1, r0
    net["ands"].append((lhs, r0, r1))
    return lhs


def _lit_not(lit: int) -> int:
    return lit ^ 1


def _lit_or(net: dict, lits: List[int]) -> int:
    # a OR b = NOT( (NOT a) AND (NOT b) )
    acc = lits[0]
    for b in lits[1:]:
        na = _add_and(net, _lit_not(acc), _lit_not(b))
        acc = _lit_not(na)
    return acc


def fold(net: dict) -> dict:
    """Fold invariant constraints into the bad outputs (ABC `fold` semantics).

    ABC's `fold` (saigConstr.c:Saig_ManDupFoldConstrs) works as follows,
    with constraint output c_i == 1 meaning "constraint violated":
      violated_cur      := c_1 OR ... OR c_N
      violated (latch)  : init 0, next := violated_cur OR violated
      property'_i       := bad_i AND NOT(violated_next)
    i.e. a property is only "reported" on traces where no constraint was ever
    violated; otherwise it is forced to 0.  Constraints are then removed.

    Appends the "constraint-violated" latch (init 0) at the END so original
    latch indices/order are preserved; every existing literal that references
    an AND gate is reindexed (+2) after the latch insertion.
    """
    from copy import deepcopy
    n = deepcopy(net)
    I = n["I"]
    L0 = n["L"]
    new_latch_lit = 2 * (I + L0 + 1)   # positive literal of the new latch var
    thresh = new_latch_lit             # literals >= this reference old AND gates

    def sh(lit):
        return lit + 2 if lit >= thresh else lit

    n["latch_next"] = [sh(x) for x in n["latch_next"]]
    n["outputs"] = [sh(x) for x in n["outputs"]]
    n["bad"] = [sh(x) for x in n["bad"]]
    # AIGER files encode a constraint output as 1=holds; ABC's fold operates on
    # the inverted "1=violated" polarity (see giaAiger.c Gia_ManInvertConstraints).
    cons = [sh(x) ^ 1 for x in n["constraints"]]
    n["constraints"] = []
    n["ands"] = [(sh(a), sh(b), sh(c)) for (a, b, c) in n["ands"]]

    n["L"] = L0 + 1
    n["latch_next"].append(0)          # placeholder for the new latch

    # violated_next = violated OR c1 OR ... OR cN
    terms = [new_latch_lit] + cons
    violated_next = _lit_or(n, terms) if len(terms) > 1 else new_latch_lit
    n["latch_next"][L0] = violated_next

    # bad'_i = bad_i AND NOT(violated_next)
    nv = _lit_not(violated_next)
    new_bad = [_add_and(n, b, nv) for b in n["bad"]]
    n["bad"] = new_bad

    n["C"] = 0
    n["A"] = len(n["ands"])
    n["M"] = n["I"] + n["L"] + n["A"]
    return n


def write(net: dict) -> bytes:
    parts = [f"aig {net['M']} {net['I']} {net['L']} {net['O']} {net['A']}"]
    if net["B"] or net["C"] or net["J"] or net["F"]:
        parts.append(f" {net['B']} {net['C']} {net['J']} {net['F']}")
    parts.append("\n")
    out = ["".join(parts).encode()]

    def lit(v):
        out.append((str(v) + "\n").encode())

    for x in net["latch_next"]:
        lit(x)
    for x in net["outputs"]:
        lit(x)
    for x in net["bad"]:
        lit(x)
    for x in net["constraints"]:
        lit(x)
    for js in net["justice"]:
        lit(len(js))
        for x in js:
            lit(x)
    for x in net["fairness"]:
        lit(x)

    buf = bytearray()
    for i, (lhs, r0, r1) in enumerate(net["ands"]):
        # (re)derive lhs to be safe against caller edits
        lhs = 2 * (net["I"] + net["L"] + i + 1)
        buf += _encode(lhs - r0)
        buf += _encode(r0 - r1)   # second delta is relative to rhs0 (aiger.c)
    out.append(bytes(buf))
    return b"".join(out)
