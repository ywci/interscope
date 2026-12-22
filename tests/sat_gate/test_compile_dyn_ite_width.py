# tests/sat_gate/test_compile_dyn_ite_width.py

from isir.verification.sat_gate.bitblast import BitBlaster
from isir.verification.sat_gate.compile_dyn import lower_term


def test_ite_inherits_expected_width():
    b = BitBlaster()
    bits = lower_term("(ite (eq (read x) 1) 1 0)", b, {"x": 1}, width=4)
    assert len(bits) == 4
