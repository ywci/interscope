# tests/unit/test_isir_to_kalyx.py

from isir.dialects import isir
from isir.lowering.isir_to_kalyx import generate, kalyx_supported


def _counter():
    mod = isir.SpecModule(name="kcount")
    mod.state_ops.append(isir.SpecStateOp(state_name="count", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="inc", condition="true",
        actions=["(write count (add (read count) 1))"]))
    return mod


def test_generate_matches_kalyx_design_shape():
    code = generate(_counter())
    assert 'From Kalyx Require Import KalyxCore KalyxSource KalyxDesugar.' in code
    assert "{{ write0(Kcount, (read0(Kcount) + |8`d1|)) }}" in code
    assert 'k_name := "kcount"' in code
    assert "desugar_action" in code and "k_regs" in code
    # the latest kalyx k_design record requires the k_inputs field
    assert "k_inputs := nil" in code


def test_kalyx_supported_rejects_unknown_ops():
    mod = _counter()
    mod.rule_ops[0].actions = ["(write count (div (read count) 2))"]
    assert kalyx_supported(mod) is not None
    assert kalyx_supported(_counter()) is None


def test_new_kalyx_ops_render():
    from isir.lowering.isir_to_kalyx import _dsl
    regs, widths = {"a", "b"}, {"a": 32, "b": 32}
    cases = {
        "shl": "(read0(Ka) << read0(Kb))",
        "shr": "(read0(Ka) >> read0(Kb))",
        "ashr": "(read0(Ka) >>> read0(Kb))",
        "mul": "(read0(Ka) * read0(Kb))",
        "neq": "(read0(Ka) != read0(Kb))",
    }
    for op, expected in cases.items():
        assert _dsl([op, ["read", "a"], ["read", "b"]], regs, widths) == expected, op

def test_gate_covers_rule_conditions():
    from isir.lowering.isir_to_kalyx import kalyx_supported
    mod = _counter()
    mod.rule_ops[0].condition = "(div (read count) 2)"
    assert kalyx_supported(mod) is not None
    mod.rule_ops[0].condition = "(eq (read count) 3)"
    assert kalyx_supported(mod) is None


def test_literal_width_follows_sibling():
    from isir.lowering.isir_to_kalyx import _dsl
    regs, widths = {"a"}, {"a": 8}
    assert _dsl(["add", ["read", "a"], 1], regs, widths) == "(read0(Ka) + |8`d1|)"
    widths = {"a": 32}
    assert _dsl(["add", ["read", "a"], 1], regs, widths) == "(read0(Ka) + |32`d1|)"


def test_multi_register_rule_and_sequence_shape():
    from isir.dialects import isir
    from isir.lowering.isir_to_kalyx import generate, kalyx_supported
    mod = isir.SpecModule(name="seq2")
    mod.state_ops.append(isir.SpecStateOp(state_name="p", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="q", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="(eq (read p) 0)",
        actions=["(write p (add (read p) 1))", "(write q (read p))"]))
    assert kalyx_supported(mod) is None
    code = generate(mod)
    assert "WKstep => {{ if (read0(Kp) == |8`d0|) then " in code
    assert "write0(Kp, (read0(Kp) + |8`d1|)) ; write0(Kq, read0(Kp))" in code
    assert "seq2_reg_t := Kp | Kq" in code


def test_kalyx_supported_accepts_input_bearing_designs():
    from isir.dialects import isir
    from isir.lowering.isir_to_kalyx import kalyx_supported, generate
    mod = _counter()
    mod.inputs.append(isir.Interface(name="inc", direction="input", data_type="bool"))
    assert kalyx_supported(mod) is None
    assert 'k_inputs := (cons ("inc", 1) nil)' in generate(mod)


def test_generate_input_design_matches_kalyx_inputdemo_shape():
    from isir.dialects import isir
    from isir.lowering.isir_to_kalyx import generate, kalyx_supported
    mod = isir.SpecModule(name="inputdemo")
    mod.inputs.append(isir.Interface(name="ra", direction="input", data_type="bits<32>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<32>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="track", condition="true",
                                        actions=["(write r (read ra))"]))
    assert kalyx_supported(mod) is None
    code = generate(mod)
    assert 'k_inputs := (cons ("ra", 32) nil)' in code
    assert 'k_body := KWrite "r" (KInput "ra")' in code


def test_compile_kalyx_input_design_end_to_end(tmp_path):
    import pytest
    if _kalyx_binary() is None:
        pytest.skip("kalyx binary not built")
    from isir.dialects import isir
    from isir.cli.compile import _compile_kalyx
    mod = isir.SpecModule(name="inputdemo2")
    mod.inputs.append(isir.Interface(name="ra", direction="input", data_type="bits<32>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<32>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="track", condition="true",
                                        actions=["(write r (add (read ra) 1))"]))
    res = _compile_kalyx(mod, tmp_path, None)
    assert res[0].success, res[0].error_message
    text = (tmp_path / "inputdemo2.futil").read_text()
    assert "component inputdemo2" in text and "ra" in text


def test_kalyx_supported_rejects_unsupported_input_ops():
    from isir.dialects import isir
    from isir.lowering.isir_to_kalyx import kalyx_supported
    mod = isir.SpecModule(name="inmul")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="m", condition="true",
        actions=["(write r (div (read a) 6))"]))
    # non-power-of-two div is not expressible in the low-level k_expr -> fail closed
    assert kalyx_supported(mod) is not None


def test_bitwise_ops_render_with_koika_dsl_tokens():
    from isir.lowering.isir_to_kalyx import _dsl
    regs, widths = {"a", "b"}, {"a": 8, "b": 8}
    assert _dsl(["and", ["read", "a"], ["read", "b"]], regs, widths) == "(read0(Ka) && read0(Kb))"
    assert _dsl(["or", ["read", "a"], ["read", "b"]], regs, widths) == "(read0(Ka) || read0(Kb))"
    assert _dsl(["xor", ["read", "a"], ["read", "b"]], regs, widths) == "(read0(Ka) ^ read0(Kb))"


def test_nary_boolean_ops_render():
    from isir.lowering.isir_to_kalyx import _dsl
    regs, widths = {"a", "b", "c"}, {"a": 8, "b": 8, "c": 8}
    assert _dsl(["and", ["read", "a"], ["read", "b"], ["read", "c"]], regs, widths) == "(read0(Ka) && read0(Kb) && read0(Kc))"
    assert _dsl(["or", ["read", "a"], ["read", "b"], ["read", "c"]], regs, widths) == "(read0(Ka) || read0(Kb) || read0(Kc))"


def test_comparison_ops_render():
    from isir.lowering.isir_to_kalyx import _dsl
    regs, widths = {"a", "b"}, {"a": 8, "b": 8}
    for op, tok in [("lt", "<"), ("le", "<="), ("lte", "<="), ("gt", ">"),
                    ("ge", ">="), ("gte", ">=")]:
        out = _dsl([op, ["read", "a"], ["read", "b"]], regs, widths)
        assert out == f"(read0(Ka) {tok} read0(Kb))", (op, out)


def test_multi_rule_designs_are_rejected():
    from isir.dialects import isir
    import pytest
    mod = isir.SpecModule(name="two")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="r1", condition="true",
                                        actions=["(write x (add (read x) 1))"]))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="r2", condition="(eq (read x) 5)",
                                        actions=["(write x 0)"]))
    assert kalyx_supported(mod) is not None
    with pytest.raises(ValueError):
        generate(mod)


def test_design_width_is_max_register_width():
    from isir.dialects import isir
    mod = isir.SpecModule(name="wide")
    mod.state_ops.append(isir.SpecStateOp(state_name="a", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="b", kind="register",
                                          data_type="bits<16>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="r", condition="true",
                                        actions=["(write a (read b))"]))
    assert 'k_width := 16' in generate(mod)


def _kalyx_binary():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for cand in (root / "third_party" / "bin" / "kalyx",
                 root / "third_party" / "kalyx" / "_build" / "default"
                 / "src" / "ocaml" / "bin" / "kalyx_main.exe"):
        if cand.exists():
            return cand
    return None


def test_compile_kalyx_skips_unsupported_designs(tmp_path):
    from isir.cli.compile import _compile_kalyx
    mod = _counter()
    mod.rule_ops[0].actions = ["(write count (div (read count) 2))"]
    res = _compile_kalyx(mod, tmp_path, None)
    assert len(res) == 1 and res[0].success is False
    assert "unsupported" in (res[0].error_message or "")


def test_compile_kalyx_end_to_end(tmp_path):
    import pytest
    if _kalyx_binary() is None:
        pytest.skip("kalyx binary not built")
    from isir.cli.compile import _compile_kalyx
    res = _compile_kalyx(_counter(), tmp_path, None)
    assert res[0].success, res[0].error_message
    futil = tmp_path / "kcount.futil"
    assert futil.exists()
    text = futil.read_text()
    assert "component kcount" in text and "std_reg" in text
    assert (tmp_path / "kcount_kalyx.v").exists()


def test_compile_kalyx_skips_when_binary_missing(tmp_path, monkeypatch):
    import isir.cli.compile as _cc
    monkeypatch.setattr(_cc, "_kalyx_binary", lambda root: None)
    res = _cc._compile_kalyx(_counter(), tmp_path, None)
    assert res[0].success is False
    assert "not installed" in (res[0].error_message or "")
    assert res[0].metadata.get("skipped")


def test_kalyx_output_matches_the_kalyx_dsladd_golden(tmp_path):
    import pytest
    if _kalyx_binary() is None:
        pytest.skip("kalyx binary not built")
    from pathlib import Path as _P
    golden = (_P(__file__).resolve().parents[2] / "third_party" / "kalyx"
              / "tests" / "golden" / "calyx" / "dsladd.futil")
    if not golden.exists():
        pytest.skip("kalyx golden files not present")
    from isir.cli.compile import _compile_kalyx
    mod = isir.SpecModule(name="dsladd")
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<32>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="add7", condition="true",
        actions=["(write r (add (read r) 7))"]))
    res = _compile_kalyx(mod, tmp_path, None)
    assert res[0].success, res[0].error_message
    text = (tmp_path / "dsladd.futil").read_text()
    assert text == golden.read_text()


def test_three_way_differential_agrees(tmp_path):
    import pytest
    if _kalyx_binary() is None:
        pytest.skip("kalyx binary not built")
    from isir.cli.compile import _calyx_binary
    if _calyx_binary() is None:
        pytest.skip("calyx compiler not available")
    from isir.lowering.rtl_differential import diff_design_three
    mod = isir.SpecModule(name="kx3")
    mod.clocks = [{"name": "clk", "edge": "posedge", "period": None}]
    mod.resets = [{"name": "rst", "polarity": "active_high", "async": False,
                   "affects": "all"}]
    mod.state_ops.append(isir.SpecStateOp(state_name="count", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="tick", condition="true",
                                        actions=["(write count (add (read count) 1))"]))
    res = diff_design_three(mod, tmp_path / "rtl_direct", tmp_path / "rtl",
                            tmp_path / "rtl_kalyx", cycles=8, seed=0)
    assert res.status == "agreed_three_paths", (res.status, res.message)


def test_differential_memory_observation_status(monkeypatch):
    from isir.lowering.rtl_differential import _memory_observation

    mod = isir.SpecModule(name="mo")
    mod.state_ops.append(isir.SpecStateOp(state_name="m", kind="memory",
                                          data_type="memory(bits<8>, 4)"))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="w", condition="true",
                                        actions=["(mem_write m 0 1)"]))
    monkeypatch.delenv("ISIR_KOIKA_MEMORY", raising=False)
    assert _memory_observation(mod) == "unobserved"
    monkeypatch.setenv("ISIR_KOIKA_MEMORY", "1")
    assert _memory_observation(mod) == "observed"
    plain = isir.SpecModule(name="mo2")
    plain.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                            data_type="bits<4>", initial=0))
    assert _memory_observation(plain) == "none"


def test_kalyx_nonzero_initial_values_emitted():
    """Non-zero initial state is supported and emitted into k_init."""
    from isir.lowering.isir_to_kalyx import generate, kalyx_supported
    mod = _counter()
    assert kalyx_supported(mod) is None
    mod.state_ops[0].initial = 5
    assert kalyx_supported(mod) is None
    line = [l for l in generate(mod).splitlines() if "k_init" in l][0]
    assert 'String.eqb n "count"' in line and "then 5" in line


def test_kalyx_compiles_new_operator_design(tmp_path):
    """`ashr` is rendered as `>>>` and must actually compile through --file."""
    from isir.cli.compile import _compile_kalyx
    if _kalyx_binary() is None:
        import pytest
        pytest.skip("kalyx binary not built")
    mod = isir.SpecModule(name="ashrtest")
    mod.state_ops.append(isir.SpecStateOp(state_name="a", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="r", condition="true",
        actions=["(write a (ashr (read a) 1))"]))
    res = _compile_kalyx(mod, tmp_path, None)
    assert res[0].success, res[0].error_message


def test_kalyx_supported_rejects_memory_designs():
    mod = _counter()
    mod.state_ops.append(isir.SpecStateOp(state_name="mem", kind="memory",
                                          data_type="memory(bits<8>, 4)"))
    mod.rule_ops[0].actions = ["(mem_write mem 0 (read count))"]
    assert kalyx_supported(mod) is not None


def test_low_level_mul_and_ite_render():
    from isir.lowering.isir_to_kalyx import _low_expr
    regs, inputs = {"r"}, {"a"}
    widths = {"r": 8, "a": 8}
    mul = _low_expr(["mul", ["read", "a"], 3], regs, inputs, widths)
    assert 'KBinop "add"' in mul and 'KBinop "lsl"' in mul
    ite = _low_expr(["ite", ["eq", ["read", "a"], 0], 1, 2], regs, inputs, widths)
    assert 'KSext 1' in ite and 'KBinop "or"' in ite


def test_compile_kalyx_input_mul_ite_end_to_end(tmp_path):
    import pytest
    if _kalyx_binary() is None:
        pytest.skip("kalyx binary not built")
    from isir.dialects import isir
    from isir.cli.compile import _compile_kalyx
    mod = isir.SpecModule(name="inops")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="true",
        actions=["(write r (ite (eq (read a) 0) (mul (read a) 3) (add (read a) 1)))"]))
    res = _compile_kalyx(mod, tmp_path, None)
    assert res[0].success, res[0].error_message
    assert (tmp_path / "inops.futil").exists()


def test_kalyx_testbench_drives_inputs():
    from isir.dialects import isir
    from isir.lowering.rtl_differential import _generate_kalyx_testbench
    mod = isir.SpecModule(name="incheck")
    mod.clocks = [{"name": "clk", "edge": "posedge", "period": None}]
    mod.resets = [{"name": "rst", "polarity": "active_high", "async": False, "affects": "all"}]
    mod.inputs.append(isir.Interface(name="ra", direction="input", data_type="bits<32>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<32>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="t", condition="true",
                                        actions=["(write r (read ra))"]))
    tb = _generate_kalyx_testbench(mod, "incheck", "incheck_kalyx", 4, 0)
    assert "reg [31:0] ra = 0;" in tb
    assert ".ra(ra)" in tb
    assert "ra = 32'd" in tb


def test_low_level_min_max_render():
    from isir.lowering.isir_to_kalyx import _low_expr
    regs, inputs = {"r"}, {"a", "b"}
    widths = {"r": 8, "a": 8, "b": 8}
    mn = _low_expr(["min", ["read", "a"], ["read", "b"]], regs, inputs, widths)
    assert 'KBinop "le"' in mn and 'KSext 1' in mn
    mx = _low_expr(["max", ["read", "a"], ["read", "b"]], regs, inputs, widths)
    assert 'KBinop "ge"' in mx and 'KSext 1' in mx


def test_low_level_mul_full_render():
    from isir.lowering.isir_to_kalyx import _low_expr
    regs, inputs = {"r"}, {"a"}
    widths = {"r": 16, "a": 8}
    mf = _low_expr(["mul_full", ["read", "a"], ["read", "a"]], regs, inputs, widths)
    assert 'KBinop "add"' in mf and 'KBinop "lsl"' in mf


def test_low_width_min_max_mul_full():
    from isir.lowering.isir_to_kalyx import _low_width
    widths = {"a": 8, "b": 16}
    assert _low_width(["min", ["read", "a"], ["read", "b"]], widths) == 16
    assert _low_width(["max", ["read", "a"], ["read", "b"]], widths) == 16
    assert _low_width(["mul_full", ["read", "a"], ["read", "b"]], widths) == 24


def test_kalyx_supported_accepts_min_max_mul_full_and_functions():
    # gelu: a function whose body uses min/max; square: mul_full.  Both must
    # be inlined and accepted (the inliner expands min/max to 3-arg clamp).
    gelu = isir.SpecModule(name="gelu")
    gelu.inputs.append(isir.Interface(name="x", direction="input", data_type="bits<8>"))
    gelu.state_ops.append(isir.SpecStateOp(state_name="out", kind="register",
                                           data_type="bits<8>", initial=0))
    gelu.functions.append({"name": "gelu", "params": [{"name": "x"}],
                           "body": "(min (max 0 (sub x 32)) 255)"})
    gelu.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="true",
        actions=["(write out (gelu x))"]))
    assert kalyx_supported(gelu) is None

    sq = isir.SpecModule(name="sq")
    sq.inputs.append(isir.Interface(name="x", direction="input", data_type="bits<8>"))
    sq.state_ops.append(isir.SpecStateOp(state_name="acc", kind="register",
                                         data_type="bits<16>", initial=0))
    sq.functions.append({"name": "square", "params": [{"name": "x"}],
                         "body": "(mul_full x x)"})
    sq.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="true",
        actions=["(write acc (square x))"]))
    assert kalyx_supported(sq) is None


def test_kalyx_supported_mul_full_exceeding_design_width_fails_closed():
    mod = isir.SpecModule(name="overflow")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.inputs.append(isir.Interface(name="b", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="true",
        actions=["(write r (mul_full (read a) (read b)))"]))
    # 8*8 = 16 > design width 8 -> fail closed rather than truncate.
    assert kalyx_supported(mod) is not None


def test_kalyx_supported_still_rejects_unknown_ops():
    # div/mod and other unsupported ops still fail closed after the extension.
    mod = isir.SpecModule(name="div6")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="true",
        actions=["(write r (div (read a) 6))"]))
    assert kalyx_supported(mod) is not None


def test_low_level_slice_render():
    from isir.lowering.isir_to_kalyx import _low_expr
    regs, inputs = {"r"}, {"a"}
    widths = {"r": 8, "a": 8}
    sl = _low_expr(["slice", ["read", "a"], 7, 0], regs, inputs, widths)
    assert 'KBinop "and"' in sl and 'KBinop "lsr"' in sl


def test_low_level_pow2_divmod_render():
    from isir.lowering.isir_to_kalyx import _low_expr
    regs, inputs = {"r"}, {"a"}
    widths = {"r": 8, "a": 8}
    dv = _low_expr(["div", ["read", "a"], 8], regs, inputs, widths)
    assert 'KBinop "lsr"' in dv and 'KConst 3' in dv
    md = _low_expr(["mod", ["read", "a"], 8], regs, inputs, widths)
    assert 'KBinop "and"' in md and 'KConst 7' in md


def test_low_level_slice_and_divmod_fail_closed():
    import pytest
    from isir.lowering.isir_to_kalyx import _low_expr
    regs, inputs = {"r"}, {"a", "b"}
    widths = {"r": 8, "a": 8, "b": 8}
    # non-literal slice bounds
    with pytest.raises(ValueError):
        _low_expr(["slice", ["read", "a"], ["read", "b"], 0], regs, inputs, widths)
    # non-power-of-two divisor
    with pytest.raises(ValueError):
        _low_expr(["div", ["read", "a"], 6], regs, inputs, widths)
    with pytest.raises(ValueError):
        _low_expr(["mod", ["read", "a"], 6], regs, inputs, widths)


def test_kalyx_supported_accepts_slice_pow2_divmod():
    mod = isir.SpecModule(name="sl")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="true",
        actions=["(write r (mod (slice (read a) 7 4) 4))"]))
    assert kalyx_supported(mod) is None


def test_generate_inlines_functions_in_low_level_path():
    from isir.lowering.isir_to_kalyx import generate
    mod = isir.SpecModule(name="gelu")
    mod.inputs.append(isir.Interface(name="x", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="out", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.functions.append({"name": "gelu", "params": [{"name": "x"}],
                          "body": "(min (max 0 (sub x 32)) 255)"})
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="true",
        actions=["(write out (gelu x))"]))
    # generate() must inline the function to le/ge comparisons (not fail on `gelu`)
    code = generate(mod)
    assert 'KBinop "le"' in code and 'KBinop "ge"' in code


def test_low_level_not_render():
    from isir.lowering.isir_to_kalyx import _low_expr, _low_width
    regs, inputs = {"r"}, {"a"}
    widths = {"r": 8, "a": 8}
    t = _low_expr(["not", ["read", "a"]], regs, inputs, widths)
    assert t == 'KBinop "eq" (KInput "a") (KConst 0)'
    assert _low_width(["not", ["read", "a"]], widths) == 1


def test_multi_rule_parallel_snapshot_staging():
    from isir.lowering.isir_to_kalyx import generate, kalyx_supported
    mod = isir.SpecModule(name="par")
    mod.inputs.append(isir.Interface(name="in", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="y", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="r1", condition="true",
        actions=["(write y (read x))"]))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="r2", condition="true",
        actions=["(write x (read in))"]))
    assert kalyx_supported(mod) is None
    code = generate(mod)
    # r1 must read the pre-state x (snapshot), not r2's new x.
    assert 'KAssign "snap_x" (KRead "x")' in code
    assert 'KWrite "y" (KVar "snap_x")' in code
    assert 'KWrite "x" (KInput "in")' in code


def test_low_level_concat_render():
    from isir.lowering.isir_to_kalyx import _low_expr, _low_width
    regs, inputs = {"r"}, {"a"}
    widths = {"r": 8, "a": 8}
    t = _low_expr(["concat", ["slice", ["read", "a"], 3, 0],
                   ["slice", ["read", "a"], 3, 0], 4], regs, inputs, widths)
    assert 'KBinop "or"' in t and 'KBinop "lsl"' in t and 'KConst 4' in t
    assert 'KBinop "and"' in t
    assert _low_width(["concat", ["read", "a"], ["read", "a"]], widths) == 16


def test_compile_kalyx_new_features_end_to_end(tmp_path):
    import pytest
    if _kalyx_binary() is None:
        pytest.skip("kalyx binary not built")
    from isir.cli.compile import _compile_kalyx
    mod = isir.SpecModule(name="newops")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="r", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="(not (eq (read a) 0))",
        actions=["(write r (min (max (slice (read a) 7 4) 0) 15))"]))
    res = _compile_kalyx(mod, tmp_path, None)
    assert res[0].success, res[0].error_message
