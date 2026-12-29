# tests/sat_gate/test_bit_manipulation.py

from isir.verification.sat_gate.bitblast import BitBlaster
from isir.verification.sat_gate.compile_dyn import lower_term
from isir.verification.sat_gate.smt_encode import _term


def test_slice_selects_bits():
    blaster = BitBlaster()
    widths = {"x": 8}
    a = [blaster.symbols.intern("x", 8) + i for i in range(8)]
    out = lower_term("(slice (read x) 3 1)", blaster, widths)
    assert out == a[1:4]  # the bits [lo..hi] = a[1], a[2], a[3]


def test_concat_orders_lsb_first():
    blaster = BitBlaster()
    widths = {"hi": 2, "lo": 3}
    hi = [blaster.symbols.intern("hi", 2) + i for i in range(2)]
    lo = [blaster.symbols.intern("lo", 3) + i for i in range(3)]
    out = lower_term("(concat (read hi) (read lo))", blaster, widths)
    assert out == lo + hi  # LSB-first: low bits ++ high bits


def test_smt_slice_and_shift_emit():
    widths = {"a": 8, "b": 8}
    env = {"a": "a", "b": "b"}
    assert _term("(slice (read a) 7 4)", widths, env) == "((_ extract 7 4) a)"
    # variable shift: the shift amount is zero-extended to the value width.
    s = _term("(shl (read a) (slice (read b) 2 0))", widths, env)
    assert s == "(bvshl a ((_ zero_extend 5) ((_ extract 2 0) b)))"


def test_smt_mul_div_mod_emit():
    widths = {"a": 4, "b": 4}
    env = {"a": "a", "b": "b"}
    # mul grows: width = wa + wb (like mul_full), so operands are zero-extended before bvmul.
    assert _term("(mul (read a) (read b))", widths, env) == "(bvmul ((_ zero_extend 4) a) ((_ zero_extend 4) b))"
    assert _term("(div (read a) (read b))", widths, env) == "(bvudiv a b)"
    assert _term("(mod (read a) (read b))", widths, env) == "(bvurem a b)"


def test_masked_and_operand_keeps_max_width():
    """`(and x c)` with a narrower constant must still render at max width.

    The masking branch extracts only the constant's width; the result must be
    zero-extended back to `_term_width`'s width or a width-trusting caller
    (`_term_at_width`, eq/compare coercion) emits an ill-sorted term.
    """
    from isir.verification.sat_gate.smt_encode import _term, _term_at_width, _term_width

    widths = {"x": 32}
    env = {"x": "x"}
    expr = ["and", ["read", "x"], 1]
    assert _term_width(expr, widths) == 32
    t = _term(expr, widths, env)
    assert t == "((_ zero_extend 31) (bvand ((_ extract 0 0) x) (_ bv1 1)))"
    assert _term_at_width(expr, 32, widths, env) == t


def test_shift_widens_narrow_operand_to_max_width():
    """`(shl 1 rb)` must be encoded at max operand width (32), not 1."""
    from isir.verification.sat_gate.smt_encode import _term, _term_width

    widths = {"rb": 32}
    env = {"rb": "rb"}
    expr = ["shl", 1, ["read", "rb"]]
    assert _term_width(expr, widths) == 32
    assert _term(expr, widths, env) == "(bvshl ((_ zero_extend 31) (_ bv1 1)) rb)"
