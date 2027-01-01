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


def test_assert_to_sva_cover_reachability():
    """A `cover` directive lowers to `assert !(P)` (unbounded reachability via
    counterexample); the direct-mode path matches."""
    spec_mod = isir.SpecModule(name="test", clocks=[], resets=[])
    spec_mod.property_ops = []
    spec_mod.directive_ops = [isir.SpecDirectiveOp(
        directive_name="goal", kind="cover", expression="(read full)")]
    assert_mod = isir_to_assert.convert(spec_mod)
    sva_code = assert_to_sva.convert(assert_mod)
    assert "assert (!(full))" in sva_code
    assert "cover (reachability)" in sva_code


def test_assert_to_vhdl_and_ovl_nary_and():
    """N-ary and/or folds over every argument in the VHDL and OVL backends."""
    from isir.lowering.assert_to_vhdl import _vhdl_expr
    from isir.lowering.assert_to_verilog_ovl import _ovl_expr
    assert _vhdl_expr(["and", "a", "b", "c"], "property") == "(a and b and c)"
    assert _ovl_expr("(and a b c)") == "(a && b && c)"


def test_assert_to_sva_variadic_and_or():
    """An N-ary `and`/`or` folds over every argument (no truncation)."""
    spec_mod = isir.SpecModule(name="test", clocks=[], resets=[])
    spec_mod.property_ops = []
    spec_mod.directive_ops = [
        isir.SpecDirectiveOp(
            directive_name="env",
            kind="assume",
            expression="(and (lte a 1) (lte 0 b) (lte b 3) (lte 0 c))",
        ),
        isir.SpecDirectiveOp(
            directive_name="alt",
            kind="assert",
            expression="(or (eq x 0) (eq x 1) (eq x 2))",
        ),
    ]
    assert_mod = isir_to_assert.convert(spec_mod)
    sva_code = assert_to_sva.convert(assert_mod)
    assert "a <= 1" in sva_code
    assert "0 <= b" in sva_code
    assert "b <= 3" in sva_code
    assert "0 <= c" in sva_code
    assert "x == 0" in sva_code
    assert "x == 2" in sva_code


def test_assert_to_sva_with_eventually():
    """Bounded liveness (`eventually P within N`) lowers to a negated immediate
    assertion ``assert !(P && __isir_liveness_cycle <= N)`` with a saturating
    cycle counter (reachability via counterexample)."""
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
    assert "reg [3:0] __isir_liveness_cycle" in sva_code
    assert "assert (!((grant) && (__isir_liveness_cycle <= 10)))" in sva_code
    assert "bounded liveness (reachability)" in sva_code
    assert "endmodule" in sva_code


def test_assert_to_sva_inline_with_eventually():
    """The inline (direct-mode) path also emits the cycle counter + negated
    reachability assertion."""
    spec_mod = isir.SpecModule(name="test", clocks=[], resets=[])
    spec_mod.property_ops = [isir.SpecPropertyOp(
        prop_name="eventual_grant",
        kind="liveness",
        expression={"kind": "eventually", "operand": "(read grant)", "bound": 10},
)]
    spec_mod.directive_ops = []
    assert_mod = isir_to_assert.convert(spec_mod)
    sva_code = assert_to_sva.convert_inline(assert_mod)
    assert "reg [3:0] __isir_liveness_cycle" in sva_code
    assert "assert (!((grant) && (__isir_liveness_cycle <= 10)))" in sva_code
    assert "bounded liveness (reachability)" in sva_code


def test_assert_to_sva_eventually_multiple_bounds():
    """Multiple bounded-liveness properties share one counter sized to the
    largest bound; each keeps its own bound in the guard."""
    spec_mod = isir.SpecModule(name="test", clocks=[], resets=[])
    spec_mod.property_ops = [
        isir.SpecPropertyOp(
            prop_name="a", kind="liveness",
            expression={"kind": "eventually", "operand": "(read a)", "bound": 3}),
        isir.SpecPropertyOp(
            prop_name="b", kind="liveness",
            expression={"kind": "eventually", "operand": "(read b)", "bound": 12}),
    ]
    spec_mod.directive_ops = []
    assert_mod = isir_to_assert.convert(spec_mod)
    sva_code = assert_to_sva.convert(assert_mod)
    # 12+1 needs 4 bits (13 -> bit_length 4)
    assert "reg [3:0] __isir_liveness_cycle" in sva_code
    assert "(__isir_liveness_cycle <= 3)" in sva_code
    assert "(__isir_liveness_cycle <= 12)" in sva_code


def test_assert_to_sva_eventually_counter_is_reset_aware():
    """The bounded-liveness counter advances only on non-reset cycles, so
    `within N` counts N active (post-reset) cycles."""
    clocks = [{"name": "clk", "edge": "posedge"}]
    resets = [{"name": "rst", "polarity": "active_high", "async": False,
               "affects": "all"}]
    spec_mod = isir.SpecModule(name="test", clocks=clocks, resets=resets,
                               state_ops=[], rule_ops=[])
    spec_mod.property_ops = [isir.SpecPropertyOp(
        prop_name="goal", kind="liveness",
        expression={"kind": "eventually", "operand": "(read grant)", "bound": 4})]
    spec_mod.directive_ops = []
    assert_mod = isir_to_assert.convert(spec_mod)
    sva_code = assert_to_sva.convert(assert_mod)
    assert "if (!(rst) && __isir_liveness_cycle <= 4)" in sva_code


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


def test_mc_non_vacuity_errors_flags_no_surviving_rule(monkeypatch):
    from isir.cli.verify import _mc_non_vacuity_errors
    from isir.lowering import koika_to_rtl as k
    from isir.dialects import isir
    mod = isir.SpecModule(name="nv")
    mod.rule_ops = [isir.SpecRuleOp(rule_name="r", condition="true",
                                    actions=["(write x 1)"])]
    mod.state_ops = [isir.SpecStateOp(state_name="x", kind="register",
                                      data_type="bits<2>", initial=0)]
    mod.property_ops = [isir.SpecPropertyOp(prop_name="p", kind="safety",
        expression={"kind": "always", "operand": "(le (read x) 3)"})]
    monkeypatch.setattr(k, "_LAST_LOWERED_RULE_COUNT", 0)
    errs = _mc_non_vacuity_errors(mod, "p", "module nv; endmodule")
    assert any("no rule body survived" in e for e in errs)


def test_mc_non_vacuity_errors_flags_missing_memory(monkeypatch):
    from isir.cli.verify import _mc_non_vacuity_errors
    from isir.lowering import koika_to_rtl as k
    from isir.dialects import isir
    mod = isir.SpecModule(name="nv")
    mod.state_ops = [isir.SpecStateOp(state_name="m", kind="memory",
                                      data_type="memory(bits<8>, 4)")]
    mod.rule_ops = [isir.SpecRuleOp(rule_name="r", condition="true",
                                    actions=["(mem_write m 0 1)"])]
    mod.property_ops = [isir.SpecPropertyOp(prop_name="p", kind="safety",
        expression={"kind": "always", "operand": "(le (mem_read m 0) 255)"})]
    monkeypatch.setattr(k, "_LAST_LOWERED_RULE_COUNT", 1)
    errs = _mc_non_vacuity_errors(mod, "p", "module nv; endmodule")
    assert any("memory 'm'" in e for e in errs)
    assert _mc_non_vacuity_errors(mod, "p", "module nv; reg [7:0] Reg_M; endmodule") == []


def test_memory_initial_fill_value_is_honoured():
    """A memory state's declared `initial` is a fill value for every cell."""
    from isir.dialects import isir
    from isir.verification.reference_semantics import initial_state
    from isir.lowering import isir_to_koika
    from isir.lowering.isir_to_rtl_direct import RtlDirectEmitter

    mod = isir.SpecModule(
        name="minit", clocks=[{"name": "clk", "edge": "posedge"}],
        resets=[{"name": "rst", "polarity": "active_high", "async": False,
                 "affects": "all"}],
        state_ops=[isir.SpecStateOp(state_name="mem", kind="memory",
                                    data_type="memory(bits<8>, 2)", initial=5)],
        rule_ops=[isir.SpecRuleOp(rule_name="w", condition="true",
                                  actions=["(mem_write mem 0 7)"])])
    assert initial_state(mod)[1] == {"mem": {0: 5, 1: 5}}
    km = isir_to_koika.convert(mod)
    assert "repeat 5 2" in "\n".join(km.state_definitions)
    text = RtlDirectEmitter(mod).emit_module()
    assert "mem[mem_reset_idx] <= 5;" in text
