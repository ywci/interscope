# src/isir/verification/sat_gate/memory_cnf.py
#
# CNF (bit-blast) encoding for small memories.
#
# mem_read m idx -> mux over cell signals m__0 .. m__D-1
# mem_transitions -> per-cell next-state expressions.

def _depth_of(shape) -> int:
    ew, aw = shape[0], shape[1]
    depth = getattr(shape, "depth", None)
    if depth:
        return min(int(depth), 1 << aw)
    return 1 << aw


def cells_of(memories):
    cells = {}
    for m, shape in memories.items():
        D = _depth_of(shape)
        cells[m] = [f"{m}__{i}" for i in range(D)]
    return cells


def _rw_read(expr, cells, partial=False):
    if isinstance(expr, list):
        if expr and expr[0] == "mem_read":
            m, idx = expr[1], expr[2]
            if m not in cells and partial:
                return ["mem_read", m, _rw_read(idx, cells, partial)]
            cs = cells[m]
            if isinstance(idx, int):
                if 0 <= idx < len(cs):
                    return ["read", cs[idx]]
                return 0  # out of range (depth-limited memory)
            idx = _rw_read(idx, cells, partial)
            acc = 0
            for i in range(len(cs) - 1, -1, -1):
                acc = ["ite", ["eq", idx, i], ["read", cs[i]], acc]
            return acc
        return [_rw_read(x, cells, partial) for x in expr]
    return expr


def _rw_val(expr, cells, partial=False):
    """rw for value terms (may contain mem_read)."""
    return _rw_read(expr, cells, partial)


def _cell_next(node, i, m, cells, partial=False):
    """Next-state expression for cell i of memory m from a memory transition."""
    if isinstance(node, list):
        op = node[0]
        if op == "mem_write":
            mem_arg, idx, val = node[1], node[2], node[3]
            if isinstance(mem_arg, str):
                assert mem_arg == m, (mem_arg, m)
                base = ["read", cells[m][i]]
            else:
                # nested store chain: apply this write on top of it
                base = _cell_next(mem_arg, i, m, cells, partial)
            if isinstance(idx, int):
                return _rw_val(val, cells, partial) if idx == i else base
            cond = ["eq", _rw_val(idx, cells, partial), i]
            return ["ite", cond, _rw_val(val, cells, partial), base]
        if op == "ite":
            return ["ite", _rw_val(node[1], cells, partial),
                    _cell_next(node[2], i, m, cells, partial),
                    _cell_next(node[3], i, m, cells, partial)]
        if op == "read" and len(node) == 2 and node[1] == m:
            return ["read", cells[m][i]]
    raise ValueError(f"unexpected memory-transition node: {str(node)[:100]}")


def build(transitions, mem_transitions, memories, widths, partial=False):
    """Return (ext_transitions, ext_widths, cells) for the CNF memory encoding."""
    cells = cells_of(memories)
    ext_tr = dict(transitions)
    ext_w = dict(widths)
    for m, (ew, aw) in memories.items():
        for i, cn in enumerate(cells[m]):
            ext_w[cn] = ew
            ext_tr[cn] = _cell_next(mem_transitions[m], i, m, cells, partial)
    return ext_tr, ext_w, cells


def memory_bits(memories) -> int:
    """Total state bits of all memories (depth x elem width)."""
    return sum(_depth_of(shape) * shape[0] for shape in memories.values())


def rewrite_mem_reads(expr, cells, partial=False):
    """Rewrite (mem_read m idx) in a predicate/term to a mux over cell signals.

    ``partial=True`` keeps reads of memories not in ``cells`` as ``mem_read``
    """
    return _rw_read(expr, cells, partial)



def memory_support(inv, transitions, mem_transitions):
    """Memory-aware cone-of-influence closure.

    Starts from read_names(inv) and closes over both the register transitions
    and the memory next-state expressions; returns the set of names (registers,
    memories, inputs) the property's inductive step can depend on.
    """
    from isir.verification.sat_gate.coi import read_names

    sup = set(read_names(inv))
    frontier = set(sup)
    while frontier:
        nxt = set()
        for r in frontier:
            if r in mem_transitions:
                nxt |= read_names(mem_transitions[r])
            if r in transitions:
                nxt |= read_names(transitions[r])
        nxt -= sup
        sup |= nxt
        frontier = nxt
    return sup


def small_memories(memories, max_bits):
    """Memories whose bit size is <= max_bits (hierarchical CNF candidates)."""
    return [m for m, (ew, aw) in memories.items()
            if (1 << aw) * ew <= max_bits]
