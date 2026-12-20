# tests/unit/test_assert_diagnostics.py
# 
# Skipped SVA assertions are recorded as structured diagnostics.

from isir.dialects import asserts
from isir.lowering import assert_to_sva


def test_skipped_assertion_is_recorded(monkeypatch):
    mod = asserts.AssertModule(name="d")
    mod.always_checks = [asserts.AssertAlwaysOp(condition="(read x)", clock="clk",
                                                label="p")]
    monkeypatch.setattr(assert_to_sva, "_sva_expr",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("bad expr")))
    assert_to_sva.convert_inline(mod, signal_widths={"x": 1})
    diags = assert_to_sva.get_assertion_diagnostics()
    assert diags and diags[0].design == "d" and "bad expr" in diags[0].reason
    assert diags[0].item == "p"


def test_successful_conversion_has_no_diagnostics():
    mod = asserts.AssertModule(name="d")
    mod.always_checks = [asserts.AssertAlwaysOp(condition="(read x)", clock="clk",
                                                label="p")]
    assert_to_sva.convert_inline(mod, signal_widths={"x": 1})
    assert assert_to_sva.get_assertion_diagnostics() == []
