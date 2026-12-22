# tests/sat_gate/test_ic3_clause_mining.py
"""B7: name-aware ABC .pla -> ISIR candidate translation."""

from isir.verification.sat_gate.ic3_clause_mining import (
    parse_aiger_latch_symbols, parse_pla, name_aware_candidates,
)

AIG_TEXT = "aig 10 2 2 0 5 1 1\nl0 Reg_Wb_count[0]\nl1 Reg_Wb_count[1]\n"


def test_parse_aiger_latch_symbols_and_pla():
    lat = parse_aiger_latch_symbols(AIG_TEXT)
    assert lat == {0: "Reg_Wb_count[0]", 1: "Reg_Wb_count[1]"}
    pla = ".i 2\n.ilb lo0 lo1\n.p 1\n1- 1\n.e\n"
    ilb, clauses = parse_pla(pla)
    assert ilb == ["lo0", "lo1"]
    assert clauses == ["1-"]


def test_name_aware_candidates_ordinal_mapping():
    pla = ".i 2\n.ilb lo0 lo1\n.p 2\n1- 1\n-1 1\n.e\n"
    cands = name_aware_candidates(AIG_TEXT, pla,
                                  {"wb_count": "Reg_Wb_count"})
    assert len(cands) == 2
    assert "wb_count" in cands[0] and "slice" in cands[0]
    assert "1" in cands[0] or "0" in cands[0]


def test_name_aware_skips_unmapped_latch():
    pla = ".i 2\n.ilb lo0 lo5\n.p 1\n11 1\n.e\n"
    assert name_aware_candidates(AIG_TEXT, pla,
                                 {"wb_count": "Reg_Wb_count"}) == []


VMAP = "latch 5 0 $auto$async2sync.cc:107:execute$78\nninitff 7\n"
RTLIL = r'''
  wire $priv@1112  # $auto$async2sync.cc:107:execute$78
  wire $pub@1055  # \rst_n
  cell $_FF_ $priv@1194  # $auto$ff.cc:337:slice$150
    connect \D $pub@1055  # \D \rst_n
    connect \Q $priv@1112  # \Q $auto$async2sync.cc:107:execute$78
  end
'''


def test_ghost_state_from_rtlil_definition():
    from isir.verification.sat_gate.ic3_clause_mining import (
        ghost_state_for_latches, extend_with_ghost_state,
    )
    ew, et, by_idx = ghost_state_for_latches(VMAP, RTLIL, {"rst_n": 1})
    assert ew == {"__houdini_l5": 1}
    assert et["__houdini_l5"] == "(read rst_n)"
    assert by_idx == {5: "__houdini_l5"}
    w2, t2, _ = extend_with_ghost_state({"rst_n": 1}, {"x": "(read x)"},
                                        VMAP, RTLIL)
    assert w2["__houdini_l5"] == 1 and t2["__houdini_l5"] == "(read rst_n)"


def test_ghost_candidates_from_pla():
    from isir.verification.sat_gate.ic3_clause_mining import ghost_candidates
    pla = ".i 1\n.ilb lo5\n.p 1\n1 1\n.e\n"
    c = ghost_candidates(pla, {5: "__houdini_l5"})
    assert c == ["(eq (read __houdini_l5) 0)"]


def test_single_bit_latch_name_without_index():
    from isir.verification.sat_gate.ic3_clause_mining import _bit_predicate
    p = _bit_predicate("Reg_Send_q", "1", {"send_q": "Reg_Send_q"})
    assert p == "(eq (slice (read send_q) 0 0) 1)"

VMAP_A = "invlatch 6 0 $auto$async2sync.cc:116:execute$88\n"
RTLIL_A = r'''
  wire $priv@1129  # $auto$async2sync.cc:116:execute$88
  wire $priv@1442  # $auto$aigmap.cc:125:execute$647
  cell $_FF_ $priv@1196  # $auto$ff.cc:337:slice$152
    connect \D $priv@1442  # \D $auto$aigmap.cc:125:execute$647
    connect \Q $priv@1129  # \Q $auto$async2sync.cc:116:execute$88
  end
  cell $assert $priv@1137  # $assert$31
    connect \A $priv@1129  # \A $auto$async2sync.cc:116:execute$88
    connect \EN $priv@1112  # \EN $auto$async2sync.cc:107:execute$78
  end
'''


def test_assert_condition_ghost_uses_predicate():
    from isir.verification.sat_gate.ic3_clause_mining import ghost_state_for_latches
    ew, et, by_idx = ghost_state_for_latches(
        VMAP_A, RTLIL_A, {}, assert_predicate="(le (read wb_count) 8)")
    assert by_idx == {6: "__houdini_l6"}
    assert et["__houdini_l6"] == "(le (read wb_count) 8)"


def test_fold_constraint_latch_literal_substitution():
    from isir.verification.sat_gate.ic3_clause_mining import name_aware_candidates
    rm = {"wb_count": "Reg_Wb_count"}
    pla = ".i 2\n.ilb lo0 lo8\n.p 1\n10 1\n.e\n"
    c = name_aware_candidates(AIG_TEXT, pla, rm, fold_latch_index=8,
                              fold_latch_value="0")
    assert c == ["(eq (slice (read wb_count) 0 0) 0)"]
    pla2 = ".i 2\n.ilb lo0 lo8\n.p 1\n11 1\n.e\n"
    assert name_aware_candidates(AIG_TEXT, pla2, rm, fold_latch_index=8,
                                 fold_latch_value="0") == []
