# tests/sat_gate/test_memory_cnf.py
#
# Tests for the small-memory CNF bit-blast.

from isir.verification.sat_gate.memory_cnf import (
    memory_bits, build, rewrite_mem_reads,
)


def test_memory_bits():
    assert memory_bits({"m": (1, 2), "n": (6, 2)}) == 4 + 24
    assert memory_bits({}) == 0


def test_rewrite_mem_read_constant_index():
    cells = {"m": ["m__0", "m__1", "m__2", "m__3"]}
    assert rewrite_mem_reads(["mem_read", "m", 2], cells) == ["read", "m__2"]


def test_rewrite_mem_read_symbolic_index_and_cells():
    cells = {"m": ["m__0", "m__1"]}
    out = rewrite_mem_reads(["mem_read", "m", ["read", "idx"]], cells)
    assert out[0] == "ite" and out[2] == ["read", "m__0"]
    assert out[3][0] == "ite" and out[3][2] == ["read", "m__1"] and out[3][3] == 0


def test_build_cell_transitions_for_constant_writes():
    # 2-cell 1-bit memory: cell0 gets NOT cell0, cell1 unchanged
    mem_trans = {
        "m": ["ite", True, ["mem_write", "m", 0, ["not", ["mem_read", "m", 0]]],
              ["read", "m"]],
    }
    tr, w, cells = build({}, mem_trans, {"m": (1, 1)}, {})
    assert cells["m"] == ["m__0", "m__1"]
    assert w["m__0"] == 1 and w["m__1"] == 1
    # the (ite True <write> <old>) wrapper is kept as-is; semantics: cell 0
    # next = NOT cell0, cell 1 next = cell1
    assert tr["m__0"][0] == "ite" and tr["m__0"][1] is True
    assert tr["m__0"][2] == ["not", ["read", "m__0"]]
    assert tr["m__1"] == ["ite", True, ["read", "m__1"], ["read", "m__1"]]


def test_rewrite_mem_reads_partial_leaves_big_memory():
    cells = {"small": ["small__0", "small__1"]}
    expr = ["and", ["mem_read", "small", 0], ["mem_read", "big", ["read", "i"]]]
    out = rewrite_mem_reads(expr, cells, partial=True)
    assert out[1] == ["read", "small__0"]
    assert out[2][0] == "mem_read" and out[2][1] == "big"


def test_memory_bits_and_cells_use_declared_depth():
    from isir.verification.sat_gate.isir_bridge import MemShape
    from isir.verification.sat_gate.memory_cnf import cells_of
    shape = MemShape(1, 5, 19)
    assert memory_bits({"m": shape}) == 19
    assert len(cells_of({"m": shape})["m"]) == 19
    # plain tuples / no depth behave as before (2^addr_width cells)
    assert memory_bits({"m": (1, 5)}) == 32
    assert len(cells_of({"m": (1, 5)})["m"]) == 32


def test_rewrite_mem_read_out_of_range_is_zero():
    cells = {"m": [f"m__{i}" for i in range(19)]}
    assert rewrite_mem_reads(["mem_read", "m", 20], cells) == 0
    assert rewrite_mem_reads(["mem_read", "m", 18], cells) == ["read", "m__18"]
