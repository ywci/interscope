# src/isir/verification/sat_gate/symbolic_index.py
#
# Symbolic-index (representative-cell) abstraction for large-memory invariants.
#
# A property / transition that only reads/writes a finite set of index terms
# (e.g. the property's index inputs, a write index, or addresses derived from
# them by slicing/arith) can be proved on the abstract state that stores only
# the cells at those terms.  Writes are abstracted with SYMBOLIC index equality:
#     cell'[t] = ite(idx == t, val, cell[t])
# and any two terms that are equal must carry equal cells (consistency).
#
# Soundness: every concrete run projects to an abstract run (reads only use
# tracked terms; write updates match by index equality; consistency holds
# initially and is preserved); any abstract state satisfying the consistency
# constraints is realizable.  So an inductive abstract invariant implies the
# concrete invariant.

from typing import Dict, List, Optional
from isir.utils.expr import parse_sexpr
from isir.verification.sat_gate.function_inliner import sexpr_to_string


def _collect_write_indices(expr, out):
    if isinstance(expr, list) and expr:
        if expr[0] == "mem_write":
            out.append(sexpr_to_string(expr[2]))
        for x in expr[1:]:
            _collect_write_indices(x, out)


def build_symbolic_index_system(inv, transitions, mem_transitions, widths,
                                memories, max_terms: int = 24):
    """Build the representative-cell abstraction; None if out of fragment.

    ``max_terms`` caps the number of tracked index terms (budget, default 24;
    configurable through GateConfig.symbolic_index_max_terms).
    """
    from isir.verification.sat_gate.smt_encode import _collect_mem_selects

    inv_l = parse_sexpr(inv) if isinstance(inv, str) else inv
    tr_l = {k: (parse_sexpr(v) if isinstance(v, str) else v)
            for k, v in transitions.items()}
    mt_l = {k: (parse_sexpr(v) if isinstance(v, str) else v)
            for k, v in mem_transitions.items()}

    def cell(m, i):
        return f"sx_{m}_{i}"

    # Collect the raw (mem, idx) read pairs — INCLUDING nested mem_reads inside a
    # computed index (e.g. `(add (mul (mem_read hset h) 16) k)`) — plus the write
    # indices.  Resolve them in dependency order: a computed index depends on its
    # nested read's term, so the nested read is assigned a cell first.
    raw_reads = []

    def _collect_reads(e):
        if isinstance(e, list) and e:
            if e[0] == "mem_read" and len(e) == 3 and e[1] in memories:
                raw_reads.append((e[1], e[2]))
            for a in e:
                _collect_reads(a)

    texts = [inv_l] + list(tr_l.values()) + list(mt_l.values())
    for text in texts:
        _collect_reads(text)
    raw_writes = []
    for text in texts:
        ws: List[str] = []
        _collect_write_indices(text, ws)
        for s in ws:
            raw_writes.append(parse_sexpr(s))

    terms: List[str] = []

    def _proc_idx(e):
        # Replace nested mem_reads with their cells; return None while a nested
        # read is not yet present in ``terms``.
        if isinstance(e, str):
            return e
        if isinstance(e, list) and e:
            if e[0] == "mem_read" and len(e) == 3 and e[1] in memories:
                s = sexpr_to_string(e[2])
                if s in terms:
                    return cell(e[1], terms.index(s))
                return None
            out = []
            for a in e:
                p = _proc_idx(a)
                if p is None:
                    return None
                out.append(p)
            return out
        return e

    pending = [(None, idx) for idx in raw_writes] + list(raw_reads)
    processed = set()
    changed = True
    while changed:
        changed = False
        for _mem, idx in pending:
            key = sexpr_to_string(idx)
            if key in processed:
                continue
            p = _proc_idx(idx)
            if p is None:
                continue
            s = sexpr_to_string(p)
            if s not in terms:
                terms.append(s)
            processed.add(key)
            changed = True

    if not terms or len(terms) > max_terms:
        return None
    tparse = [parse_sexpr(t) for t in terms]

    def abs_expr(x):
        if isinstance(x, str):
            return x
        if not isinstance(x, list):
            return x
        if x and x[0] == "mem_read":
            idx = abs_expr(x[2])  # recursively resolve nested reads in the index
            s = sexpr_to_string(idx)
            if s not in terms:
                raise ValueError("untracked mem_read index")
            return cell(x[1], terms.index(s))
        return [x[0]] + [abs_expr(a) for a in x[1:]]

    trans: Dict[str, object] = {}
    cell_w: Dict[str, int] = {}
    for m, (ew, aw) in memories.items():
        for i in range(len(terms)):

            def walk(y):
                if isinstance(y, list) and y:
                    if y[0] == "ite":
                        return ["ite", abs_expr(y[1]), walk(y[2]), walk(y[3])]
                    if y[0] == "mem_write":
                        # Nested store chain: (store (store A i1 v1) i2 v2).
                        # Recursively walk the base memory so
                        #   select(store(A', i2, v2), t) = ite(t=i2, v2, select(A', t))
                        # composes across the chain.
                        base = walk(y[1]) if isinstance(y[1], list) else cell(m, i)
                        return ["ite", ["eq", y[2], tparse[i]],
                                abs_expr(y[3]), base]
                    if y[0] == "read" and len(y) == 2 and y[1] == m:
                        return cell(m, i)
                return abs_expr(y)

            nm = cell(m, i)
            trans[nm] = walk(mt_l[m])
            cell_w[nm] = ew

    for k, v in tr_l.items():
        trans[k] = abs_expr(v)

    wabs = dict(widths)
    wabs.update(cell_w)

    from isir.verification.sat_gate.compile_dyn import struct_width

    def _add_const(t):
        """Split an add-chain of integer literals: (add ... (add BASE c)...).

        Returns (base_expr, constant) — e.g. ((add (add X 256) 1)) -> (X, 257).
        """
        c = 0
        while isinstance(t, list) and len(t) == 3 and t[0] == "add":
            if isinstance(t[2], int):
                c += t[2]
                t = t[1]
            elif isinstance(t[1], int):
                c += t[1]
                t = t[2]
            else:
                break
        return t, c

    def _mul_pow2(e):
        """Return the power-of-two constant for ``(mul X 2^k)``, else None."""
        if (isinstance(e, list) and len(e) == 3 and e[0] == "mul"
                and isinstance(e[2], int) and e[2] > 0
                and (e[2] & (e[2] - 1)) == 0):
            return e[2]
        return None

    def _distinct(t1, t2):
        """Distinct index terms -> no consistency constraint needed.

        Distinct integer literals are trivially distinct.  Otherwise: same
        add-offset base with different in-range constants -> distinct.
        ``eq`` is lowered at width _wc = max(struct_width(t1), struct_width(t2));
        the add chain is evaluated modulo 2**_wc.  If both terms are the same
        base expression plus constants c1 != c2 with |c1 - c2| < 2**_wc, the
        equality is always false, so no consistency constraint is needed.
        """
        b1, c1 = _add_const(t1)
        b2, c2 = _add_const(t2)
        if c1 == c2:
            return False
        if b1 == b2:
            wc = max(struct_width(t1, widths), struct_width(t2, widths))
            return abs(c1 - c2) < (1 << wc)
        # Different bases, both ``(mul X 2^k)`` with the same 2^k and different
        # constants: (X1*2^k + C1) != (X2*2^k + C2) since the low k bits differ.
        p1 = _mul_pow2(b1)
        p2 = _mul_pow2(b2)
        if p1 is not None and p1 == p2:
            k = p1.bit_length() - 1
            if 0 <= c1 < p1 and 0 <= c2 < p1:
                return True
        return False

    cons = []
    for i in range(len(terms)):
        for j in range(i + 1, len(terms)):
            if _distinct(tparse[i], tparse[j]):
                continue
            eqs = ["and"] + [["eq", cell(m, i), cell(m, j)] for m in memories]
            cons.append(["implies", ["eq", tparse[i], tparse[j]], eqs])
    if cons:
        cons_i = ["and"] + cons
        inv_abs = ["and", cons_i, abs_expr(inv_l)]
    else:
        inv_abs = abs_expr(inv_l)

    init = {cell(m, i): 0 for m in memories for i in range(len(terms))}
    return {"inv": inv_abs, "transitions": trans, "widths": wabs,
            "init": init, "terms": terms}


def build_hierarchical_system(inv, transitions, mem_transitions, widths,
                              memories, small_memories, max_terms: int = 24):
    """Compose the small-memory CNF layer with the symbolic-index abstraction.

    ``small_memories`` (names) are bit-blasted by ``memory_cnf`` (exact); the
    remaining "big" memories are represented by representative cells at the
    tracked index terms (symbolic index, see build_symbolic_index_system).
    Returns a system dict of the same shape as build_symbolic_index_system
    (inv / transitions / widths / init / terms) plus ``small`` (the CNF'd
    memory names) and ``cells`` (their cell names).

    Soundness: the CNF layer is exact, the symbolic-index layer is an
    over-approximation; an inductive abstract invariant implies the concrete
    one.  Returns None when the composition is empty or the tracked terms
    exceed ``max_terms``.
    """
    from isir.verification.sat_gate import memory_cnf as _mc

    def _l(x):
        return parse_sexpr(x) if isinstance(x, str) else x

    inv = _l(inv)
    transitions = {k: _l(v) for k, v in (transitions or {}).items()}
    mem_transitions = {k: _l(v) for k, v in mem_transitions.items()}
    small = {m: memories[m] for m in small_memories if m in memories}
    big = {m: v for m, v in memories.items() if m not in small}
    if not small or not big:
        return None
    mt_small = {m: mem_transitions[m] for m in small if m in mem_transitions}
    if len(mt_small) != len(small):
        return None
    ext_tr, ext_w, cells = _mc.build(
        transitions, mt_small, small, widths, partial=True)
    inv_rw = _mc.rewrite_mem_reads(inv, cells, partial=True)
    mt_big = {m: _mc.rewrite_mem_reads(mem_transitions[m], cells, partial=True)
              for m in big if m in mem_transitions}
    if len(mt_big) != len(big):
        return None
    sx = build_symbolic_index_system(inv_rw, ext_tr, mt_big, ext_w, big,
                                     max_terms=max_terms)
    if sx is None:
        return None
    # small-memory cells start at zero (same assumption as the memory-CNF path)
    for cs in cells.values():
        for cn in cs:
            sx["init"].setdefault(cn, 0)
    sx["small"] = sorted(small)
    sx["cells"] = cells
    return sx
