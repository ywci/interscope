# tests/unit/test_lowering.py
#
# Unit tests for lowering passes: isir_to_assert, assert_to_sva,
# assert_to_vhdl, assert_to_verilog_ovl.

import pytest
from isir.dialects import isir
from isir.dialects import asserts
from isir.lowering import isir_to_assert
from isir.lowering import assert_to_sva
from isir.lowering import assert_to_vhdl
from isir.lowering import assert_to_verilog_ovl


def create_test_spec_module():
    """Return a SpecModule with basic clock, reset, directives, and a simple boolean property."""
    clocks = [{"name": "clk", "edge": "posedge"}]
    resets = [{"name": "rst", "polarity": "active_high", "async": False, "affects": "all"}]

    directives = [
        isir.SpecDirectiveOp(
            directive_name="no_simultaneous",
            kind="assume",
            expression="(not (and enqueue dequeue))",
),
        isir.SpecDirectiveOp(
            directive_name="always_not_full",
            kind="assert",
            expression="(implies (read full) (not enqueue))",
),
        isir.SpecDirectiveOp(
            directive_name="full_reached",
            kind="cover",
            expression="(read full)",
),
    ]

    prop_op = isir.SpecPropertyOp(
        prop_name="no_overflow",
        kind="safety",
        expression={"kind": "always", "operand": "(not (and (read full) enqueue))"},
)

    spec_module = isir.SpecModule(
        name="fifo",
        clocks=clocks,
        resets=resets,
        state_ops=[],
        rule_ops=[],
        property_ops=[prop_op],
        directive_ops=directives,
)
    return spec_module


def test_isir_to_assert_basic():
    spec_mod = create_test_spec_module()
    assert_mod = isir_to_assert.convert(spec_mod)

    assert assert_mod.name == "fifo_assertions"
    assert assert_mod.clock is not None
    assert assert_mod.clock.clock_name == "clk"
    assert assert_mod.reset is not None
    assert "rst" in assert_mod.reset.reset_condition

    assert len(assert_mod.assumptions) == 1
    assume = assert_mod.assumptions[0]
    assert assume.condition == "(not (and enqueue dequeue))"

    assert len(assert_mod.always_checks) == 2
    always_conditions = [a.condition for a in assert_mod.always_checks]

    assert any("(implies (read full) (not enqueue))" in c for c in always_conditions)
    assert any("(not (and (read full) enqueue))" in c for c in always_conditions)

    assert len(assert_mod.properties) == 0

    assert len(assert_mod.covers) == 1
    cover = assert_mod.covers[0]
    assert cover.condition == "(read full)"


def test_isir_to_assert_eventually_property():
    """Eventually properties are lowered to AssertPropertyOp with kind=eventually."""
    spec_mod = isir.SpecModule(
        name="test",
        clocks=[{"name": "clk", "edge": "posedge"}],
        resets=[],
)
    prop_op = isir.SpecPropertyOp(
        prop_name="eventual_grant",
        kind="liveness",
        expression={"kind": "eventually", "operand": "(read grant)", "bound": 10},
)
    spec_mod.property_ops = [prop_op]
    spec_mod.directive_ops = []

    assert_mod = isir_to_assert.convert(spec_mod)
    assert len(assert_mod.properties) == 1
    assert assert_mod.properties[0].kind == "eventually"
    assert assert_mod.properties[0].bound == 10


def test_isir_to_assert_after_property():
    """Bounded `after k` properties lower to AssertPropertyOp kind=after."""
    spec_mod = isir.SpecModule(
        name="test",
        clocks=[{"name": "clk", "edge": "posedge"}],
        resets=[],
    )
    prop_op = isir.SpecPropertyOp(
        prop_name="pc_nonneg_after_3",
        kind="bounded",
        expression={"kind": "after", "operand": "(ge (read PC) 0)", "bound": 3},
    )
    spec_mod.property_ops = [prop_op]
    spec_mod.directive_ops = []

    assert_mod = isir_to_assert.convert(spec_mod)
    assert len(assert_mod.properties) == 1
    assert assert_mod.properties[0].kind == "after"
    assert assert_mod.properties[0].bound == 3


def test_assert_to_vhdl_with_after():
    """The VHDL backend emits PSL `next_e[bound]` for after properties."""
    spec_mod = isir.SpecModule(
        name="test",
        clocks=[{"name": "clk", "edge": "posedge"}],
        resets=[],
    )
    prop_op = isir.SpecPropertyOp(
        prop_name="pc_nonneg_after_3",
        kind="bounded",
        expression={"kind": "after", "operand": "(ge (read PC) 0)", "bound": 3},
    )
    spec_mod.property_ops = [prop_op]
    spec_mod.directive_ops = []

    assert_mod = isir_to_assert.convert(spec_mod)
    vhdl_code = assert_to_vhdl.convert(assert_mod)
    assert "next_e[3]" in vhdl_code


def test_assert_to_sva_basic():
    spec_mod = create_test_spec_module()
    assert_mod = isir_to_assert.convert(spec_mod)
    sva_code = assert_to_sva.convert(assert_mod)

    assert "module fifo_assertions" in sva_code
    assert "assert" in sva_code
    assert "assume" in sva_code or "// assume" in sva_code
    assert "cover" in sva_code or "// cover" in sva_code


def test_assert_to_sva_with_eventually():
    """The procedural SVA backend skips eventually properties; the module should be empty."""
    spec_mod = isir.SpecModule(name="test", clocks=[], resets=[])
    prop_op = isir.SpecPropertyOp(
        prop_name="eventual_grant",
        kind="liveness",
        expression={"kind": "eventually", "operand": "(read grant)", "bound": 10},
)
    spec_mod.property_ops = [prop_op]
    spec_mod.directive_ops = []
    assert_mod = isir_to_assert.convert(spec_mod)
    sva_code = assert_to_sva.convert(assert_mod)
    assert "s_eventually" not in sva_code
    assert "endmodule" in sva_code


def test_assert_to_vhdl_basic():
    spec_mod = create_test_spec_module()
    assert_mod = isir_to_assert.convert(spec_mod)
    vhdl_code = assert_to_vhdl.convert(assert_mod)

    assert "package fifo_assertions" in vhdl_code
    assert "assume always" in vhdl_code
    assert "assert always" in vhdl_code
    assert "cover {" in vhdl_code
    assert "default clock is rising_edge(clk)" in vhdl_code


def test_assert_to_ovl_basic():
    spec_mod = create_test_spec_module()
    assert_mod = isir_to_assert.convert(spec_mod)
    ovl_code = assert_to_verilog_ovl.convert(assert_mod)

    assert "module fifo_assertions" in ovl_code
    assert "ovl_assert_always" in ovl_code
    assert "ovl_cover" in ovl_code
    assert "assert property" not in ovl_code


def test_assert_to_ovl_unsupported_property():
    spec_mod = isir.SpecModule(name="test", clocks=[], resets=[])
    prop_op = isir.SpecPropertyOp(
        prop_name="eventual_grant",
        kind="liveness",
        expression={"kind": "eventually", "operand": "(read grant)"},
)
    spec_mod.property_ops = [prop_op]
    spec_mod.directive_ops = []
    assert_mod = isir_to_assert.convert(spec_mod)
    with pytest.raises(NotImplementedError, match="OVL backend does not support"):
        assert_to_verilog_ovl.convert(assert_mod)


def test_assert_to_ovl_unsupported_sequence():
    assert_mod = asserts.AssertModule(name="test")
    seq_op = asserts.AssertSequenceOp(sequence=["req", "##1 grant"])
    assert_mod.sequences = [seq_op]
    with pytest.raises(NotImplementedError, match="OVL backend does not support"):
        assert_to_verilog_ovl.convert(assert_mod)


def test_isir_to_assert_emits_assumed_invariants():
    """assumed invariants become SVA assumptions (matching the Koika Axiom path);
    non-assumed invariants are not emitted as assumptions."""
    spec_mod = create_test_spec_module()
    spec_mod.invariants.append({"name": "widened", "operand": "(le (read count) 3)",
                                "assumed": True})
    spec_mod.invariants.append({"name": "provable", "operand": "(le (read count) 7)",
                                "assumed": False})
    assert_mod = isir_to_assert.convert(spec_mod)
    labels = [a.label for a in assert_mod.assumptions]
    assert "assumed_widened" in labels
    assert not any("provable" in (l or "") for l in labels)


def test_rtl_signal_map_keeps_existing_n_reset_suffix():
    """A reset already named rst_n must not become rst_n_n in the bind map."""
    from isir.cli.verify import _rtl_signal_map
    spec_mod = create_test_spec_module()
    spec_mod.resets[0]["name"] = "rst_n"
    signal_map, inverted = _rtl_signal_map(spec_mod)
    assert signal_map["rst_n"] == "rst_n"
    assert inverted is True


def test_verify_direct_tb_uses_spec_clock_name_and_no_trailing_comma():
    from isir.lowering.verify_direct import _tb
    spec_mod = create_test_spec_module()
    spec_mod.clocks[0]["name"] = "clock"
    tb = _tb(spec_mod, [], 2)
    assert "@(posedge clock)" in tb and "posedge clk" not in tb
    assert "dut(.clock(clock), .rst(rst));" in tb
