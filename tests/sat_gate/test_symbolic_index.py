# tests/sat_gate/test_symbolic_index.py
#
# Generic tests for the symbolic-index (representative-cell) abstraction
# — uses a synthetic two-index memory, not a named design.

from isir.verification.sat_gate.function_inliner import sexpr_to_string
from isir.verification.sat_gate.symbolic_index import (
    build_symbolic_index_system,
)


def _tiny():
    widths = {"i": 2, "j": 2, "idx": 2, "we": 1, "wd": 1}
    memories = {"m": (1, 2)}
    mem_transitions = {
        "m": "(ite (read we) (mem_write m idx (read wd)) (read m))"
    }
    inv = "(implies (eq (mem_read m i) 1) (eq (mem_read m j) 1))"
    return build_symbolic_index_system(
        inv, {}, mem_transitions, widths, memories)


def test_symbolic_index_builds_terms_cells_and_consistency():
    sx = _tiny()
    assert sx is not None
    # tracked index terms: the two property indices + the write index
    assert set(sx["terms"]) == {"i", "j", "idx"}
    assert set(sx["transitions"]) == {"sx_m_0", "sx_m_1", "sx_m_2"}
    assert sx["widths"]["sx_m_0"] == 1
    assert sx["init"] == {"sx_m_0": 0, "sx_m_1": 0, "sx_m_2": 0}
    # consistency: one implication per (i<j) term pair
    txt = sexpr_to_string(sx["inv"])
    assert "implies" in txt
    # the cell transition uses symbolic index equality (eq idx t)
    t = sexpr_to_string(sx["transitions"]["sx_m_0"])
    assert "eq" in t


def test_symbolic_index_without_writes_is_identity():
    widths = {"i": 2, "j": 2}
    memories = {"m": (1, 2)}
    sx = build_symbolic_index_system(
        "(eq (mem_read m i) (mem_read m j))", {}, {"m": "(read m)"},
        widths, memories)
    assert sx is not None
    assert set(sx["terms"]) == {"i", "j"}
    # no write => cell next-state is the cell itself
    assert sexpr_to_string(sx["transitions"]["sx_m_0"]) == "sx_m_0"


def test_symbolic_index_max_terms_is_configurable():
    widths = {"i": 2, "j": 2, "idx": 2, "we": 1, "wd": 1}
    memories = {"m": (1, 2)}
    mt = {"m": "(ite (read we) (mem_write m idx (read wd)) (read m))"}
    inv = "(implies (eq (mem_read m i) 1) (eq (mem_read m j) 1))"
    assert build_symbolic_index_system(inv, {}, mt, widths, memories) is not None
    assert build_symbolic_index_system(
        inv, {}, mt, widths, memories, max_terms=1) is None


def test_build_hierarchical_system_composes_small_cnf_and_big_index():
    from isir.verification.sat_gate.symbolic_index import build_hierarchical_system
    widths = {"i": 2, "j": 2, "idx": 2, "we": 1, "wd": 1}
    memories = {"small": (1, 1), "big": (1, 2)}
    mem_transitions = {
        "small": "(ite (read we) (mem_write small 0 1) (read small))",
        "big": "(ite (read we) (mem_write big idx (read wd)) (read big))",
    }
    inv = "(implies (eq (mem_read small 0) 1) (eq (mem_read big i) 1))"
    sx = build_hierarchical_system(inv, {}, mem_transitions, widths,
                                   memories, ["small"])
    assert sx is not None
    assert sx["small"] == ["small"]
    # small memory is bit-blasted to its 2 cells (and their transitions exist)
    assert "small__0" in sx["transitions"] and "small__1" in sx["transitions"]
    assert sx["widths"]["small__0"] == 1
    assert sx["init"]["small__0"] == 0 and sx["init"]["small__1"] == 0
    # only the big-memory index terms remain tracked (i from inv, idx from write)
    assert set(sx["terms"]) == {"i", "idx"}


def test_build_hierarchical_system_requires_both_layers():
    from isir.verification.sat_gate.symbolic_index import build_hierarchical_system
    widths = {"i": 1}
    memories = {"m": (1, 1)}
    mt = {"m": "(read m)"}
    # all memories CNF'd / none CNF'd -> None
    assert build_hierarchical_system("(eq (mem_read m i) 1)", {}, mt,
                                     widths, memories, ["m"]) is None
    assert build_hierarchical_system("(eq (mem_read m i) 1)", {}, mt,
                                     widths, memories, []) is None
