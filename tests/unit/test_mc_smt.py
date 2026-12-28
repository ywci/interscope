# tests/unit/test_mc_smt.py
#
# Unit tests for the SMT-route model checker (Path B, Phase 1): full-design
# inductive checks with memories, no operator drops.

import shutil
import pytest
from isir.dialects import isir
from isir.verification.mc_smt import run_smt_mc


pytestmark = pytest.mark.skipif(shutil.which("z3") is None, reason="z3 not installed")


def _counter():
    mod = isir.SpecModule(name="counter")
    mod.state_ops.append(isir.SpecStateOp(state_name="count", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="inc", condition="(lt (read count) 15)",
        actions=["(write count (add (read count) 1))"]))
    return mod


def test_counter_bound_inductive():
    mod = _counter()
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="count_bound", kind="safety",
        expression={"kind": "always", "operand": "(le (read count) 15)"}))
    res = run_smt_mc(mod, "count_bound")
    assert res is not None and res["status"] == "proved"


def test_base_counterexample_reported():
    mod = _counter()
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="count_negative", kind="safety",
        expression={"kind": "always", "operand": "(lt (read count) 0)"}))
    res = run_smt_mc(mod, "count_negative")
    assert res is not None and res["status"] == "counterexample"


def test_cti_reachable_reports_counterexample():
    """IND_STEP SAT with a reachable CTI + verified composed replay is a real CEX."""
    mod = _counter()
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="count_zero", kind="safety",
        expression={"kind": "always", "operand": "(eq (read count) 0)"}))
    res = run_smt_mc(mod, "count_zero")
    assert res is not None and res["status"] == "counterexample"


def test_memory_cti_reachable_reports_counterexample():
    """A reachable memory-design CTI with a verified composed replay is a CEX."""
    mod = isir.SpecModule(name="memcti")
    mod.state_ops.append(isir.SpecStateOp(state_name="wptr", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="m", kind="memory",
        data_type={"type": "memory", "elem": "bits<8>", "depth": 16}))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="push", condition="(lt (read wptr) 15)",
        actions=["(write wptr (add (read wptr) 1))",
                 "(mem_write m (read wptr) 255)"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="wptr_zero", kind="safety",
        expression={"kind": "always", "operand": "(eq (read wptr) 0)"}))
    res = run_smt_mc(mod, "wptr_zero")
    assert res is not None and res["status"] == "counterexample"


def test_mem_read_dependent_cti_reported():
    """A CTI carried by a memory read is extracted, probed, and replayed."""
    mod = isir.SpecModule(name="memval2")
    mod.state_ops.append(isir.SpecStateOp(state_name="ptr", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="m", kind="memory",
        data_type={"type": "memory", "elem": "bits<8>", "depth": 4}))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="store255", condition="true",
        actions=["(mem_write m (read ptr) 255)"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="m_254", kind="safety",
        expression={"kind": "always", "operand": "(le (mem_read m (read ptr)) 254)"}))
    res = run_smt_mc(mod, "m_254")
    assert res is not None and res["status"] == "counterexample"


def test_memory_design_inductive():
    mod = isir.SpecModule(name="memfifo")
    mod.state_ops.append(isir.SpecStateOp(state_name="wptr", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="m", kind="memory",
        data_type={"type": "memory", "elem": "bits<8>", "depth": 16}))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="push", condition="(lt (read wptr) 15)",
        actions=["(write wptr (add (read wptr) 1))",
                 "(mem_write m (read wptr) 255)"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="wptr_bound", kind="safety",
        expression={"kind": "always", "operand": "(le (read wptr) 15)"}))
    res = run_smt_mc(mod, "wptr_bound")
    assert res is not None and res["status"] == "proved"


def test_mem_read_operand_inductive():
    """An operand that reads the memory itself is SMT-expressible."""
    mod = isir.SpecModule(name="memval")
    mod.state_ops.append(isir.SpecStateOp(state_name="ptr", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="m", kind="memory",
        data_type={"type": "memory", "elem": "bits<8>", "depth": 4}))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="store255", condition="true",
        actions=["(mem_write m (read ptr) 255)"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="m_255", kind="safety",
        expression={"kind": "always", "operand": "(le (mem_read m (read ptr)) 255)"}))
    res = run_smt_mc(mod, "m_255")
    assert res is not None and res["status"] == "proved"


def test_unsupported_token_fails_closed():
    mod = _counter()
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="odd_prop", kind="safety",
        expression={"kind": "always", "operand": "(frobnicate (read count))"}))
    assert run_smt_mc(mod, "odd_prop") is None


def test_driven_inputs_change_verdict():
    """Driven mode pins inputs to all-ones (the sby environment): the same
    design that fails under a free input sequence proves when driven."""
    mod = isir.SpecModule(name="selinc")
    mod.inputs.append(isir.Interface(name="sel", direction="input", data_type="bits<2>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="count", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="inc_on_sel1", condition="true",
        actions=["(write count (ite (eq (read sel) 1) (add (read count) 1) (read count)))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="count_zero", kind="safety",
        expression={"kind": "always", "operand": "(le (read count) 0)"}))
    assert run_smt_mc(mod, "count_zero")["status"] == "counterexample"
    assert run_smt_mc(mod, "count_zero", input_mode="driven")["status"] == "proved"


def test_signed_widths_compile_and_prove():
    """`signed<bits<N>>` registers get widths and verify on the full design."""
    mod = isir.SpecModule(name="smax")
    mod.state_ops.append(isir.SpecStateOp(state_name="s_sum", kind="register",
                                          data_type="signed<bits<16>>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="accum", condition="(lt (read s_sum) 100)",
        actions=["(write s_sum (add (read s_sum) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="j_bounds", kind="safety",
        expression={"kind": "always", "operand": "(le (read s_sum) 100)"}))
    res = run_smt_mc(mod, "j_bounds")
    assert res is not None and res["status"] == "proved"


def test_signed_width_extraction():
    from isir.verification.sat_gate.isir_bridge import _extract_width
    assert _extract_width("bits<8>") == 8
    assert _extract_width("signed<bits<32>>") == 32
    assert _extract_width("bool") == 1
    assert _extract_width("memory(bits<8>,16)") is None


def _blackbox_module():
    mod = isir.SpecModule(name="pwl_uf")
    mod.inputs.append(isir.Interface(name="x", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="acc", kind="register",
                                          data_type="bits<16>", initial=0))
    mod.functions.append({"name": "exp", "params": [{"name": "x", "type": "bits<8>"}],
                          "return": "bits<16>", "body": None,
                          "recursive": False, "measure": None})
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="apply", condition="true",
        actions=["(write acc (exp (read x)))"]))
    return mod


def test_blackbox_function_reflexivity_proves():
    """A declared blackbox becomes an SMT UF: reflexivity is inductive."""
    mod = _blackbox_module()
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="exp_stable", kind="safety",
        expression={"kind": "always", "operand": "(eq (exp (read x)) (exp (read x)))"}))
    res = run_smt_mc(mod, "exp_stable")
    assert res is not None and res["status"] == "proved"


def test_blackbox_function_in_transition_proves():
    """UF declarations thread through transitions (the PWL accumulation shape)."""
    mod = _blackbox_module()
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="acc_bound", kind="safety",
        expression={"kind": "always", "operand": "(le (read x) 255)"}))
    res = run_smt_mc(mod, "acc_bound")
    assert res is not None and res["status"] == "proved"


def test_undeclared_function_still_fails_closed():
    mod = _blackbox_module()
    mod.functions = []  # `exp` is now an undeclared token
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="exp_undecl", kind="safety",
        expression={"kind": "always", "operand": "(eq (exp (read x)) (exp (read x)))"}))
    assert run_smt_mc(mod, "exp_undecl") is None


def test_ashr_arithmetic_shift_supported():
    """`ashr` maps to z3's bvashr (PWL normalize shape)."""
    mod = isir.SpecModule(name="ashr_mod")
    mod.state_ops.append(isir.SpecStateOp(state_name="acc", kind="register",
                                          data_type="signed<bits<16>>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="normalize", condition="true",
        actions=["(write acc (ashr (read acc) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="acc_nonneg", kind="safety",
        expression={"kind": "always", "operand": "(ge (read acc) 0)"}))
    res = run_smt_mc(mod, "acc_nonneg")
    assert res is not None and res["status"] == "proved"


def test_gte_lte_aliases_supported():
    """`gte`/`lte` (reference-evaluator aliases) map to bvuge/bvule."""
    mod = isir.SpecModule(name="aliases")
    mod.state_ops.append(isir.SpecStateOp(state_name="acc", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="inc", condition="(lt (read acc) 200)",
        actions=["(write acc (add (read acc) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="acc_lte", kind="safety",
        expression={"kind": "always", "operand": "(lte (read acc) 200)"}))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="acc_gte", kind="safety",
        expression={"kind": "always", "operand": "(gte (read acc) 0)"}))
    assert run_smt_mc(mod, "acc_lte")["status"] == "proved"
    assert run_smt_mc(mod, "acc_gte")["status"] == "proved"


def test_supported_op_surface_renders():
    """Drift guard: every op the classifier admits renders in the encoder.

    `min`/`max` are expanded to `clamp` by the function inliner before the
    encoder, so they are exempt here.
    """
    from isir.verification.sat_gate.smt_encode import SMT_SUPPORTED_OPS, _term, _pred
    widths = {"a": 8, "b": 8, "p": 1, "q": 1, "x": 8, "i": 4}
    env = {"a": "a", "b": "b", "p": "p", "q": "q", "x": "x", "i": "i", "m": "m"}
    memories = {"m": (8, 4)}
    term_shapes = {
        "read": ["read", "x"], "prev": ["prev", "x"],
        "mem_read": ["mem_read", "m", "i"],
        "mem_write": ["mem_write", "m", "i", "a"],
        "const": ["const", 5], "add": ["add", "a", "b"], "sub": ["sub", "a", "b"],
        "ite": ["ite", "p", "a", "b"], "and": ["and", "p", "q"],
        "or": ["or", "p", "q"], "xor": ["xor", "a", "b"], "slice": ["slice", "a", 7, 0],
        "concat": ["concat", "a", "b"], "mul": ["mul", "a", "b"],
        "mul_full": ["mul_full", "a", "b"], "div": ["div", "a", "b"],
        "mod": ["mod", "a", "b"], "rem": ["rem", "a", "b"],
        "shl": ["shl", "a", "b"], "shr": ["shr", "a", "b"],
        "ashr": ["ashr", "a", "b"], "lshift": ["lshift", "a", "b"],
        "rshift": ["rshift", "a", "b"], "clamp": ["clamp", "min", "a", "b"],
    }
    pred_shapes = {
        "not": ["not", "p"], "implies": ["implies", "p", "q"],
        "eq": ["eq", "a", "b"], "neq": ["neq", "a", "b"],
        "le": ["le", "a", "b"], "lte": ["lte", "a", "b"],
        "ge": ["ge", "a", "b"], "gte": ["gte", "a", "b"],
        "lt": ["lt", "a", "b"], "gt": ["gt", "a", "b"],
    }
    for op in sorted(SMT_SUPPORTED_OPS):
        if op in ("min", "max"):
            continue  # expanded to clamp by the inliner
        if op in term_shapes:
            rendered = _term(term_shapes[op], widths, env, memories=memories)
            assert "unsupported" not in rendered, f"{op} did not render"
        elif op in pred_shapes:
            rendered = _pred(pred_shapes[op], widths, env, memories=memories)
            assert "unsupported" not in rendered, f"{op} did not render"
        else:
            raise AssertionError(f"no smoke shape for canonical op {op}")


def test_driven_bare_input_predicate_proves():
    """P1.1: driven mode converts a bare input predicate to `const`; the
    predicate encoder must accept it."""
    mod = isir.SpecModule(name="baredrive")
    mod.inputs.append(isir.Interface(name="en", direction="input", data_type="bool"))
    mod.state_ops.append(isir.SpecStateOp(state_name="acc", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="true",
        actions=["(write acc (ite (read en) (add (read acc) 1) (read acc)))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="en_high", kind="safety",
        expression={"kind": "always", "operand": "(read en)"}))
    res = run_smt_mc(mod, "en_high", input_mode="driven")
    assert res is not None and res["status"] == "proved"


def test_unresolved_cti_emits_model(caplog):
    """P1.2: an unresolved CTI logs its (s, s') models for diagnosis."""
    import logging
    mod = isir.SpecModule(name="ctilog")
    mod.state_ops.append(isir.SpecStateOp(state_name="count", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="inc", condition="true",
        actions=["(write count (add (read count) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="count_zero", kind="safety",
        expression={"kind": "always", "operand": "(eq (read count) 0)"}))
    with caplog.at_level(logging.INFO, logger="isir.verification.mc_smt"):
        run_smt_mc(mod, "count_zero")
    assert any("CTI for 'count_zero'" in r.message for r in caplog.records)


def test_bitwise_alias_heads_normalize_and_verify():
    """C-style `&`/`|`/`>>`/`<<` heads normalize to the canonical ops and
    verify through the SMT route."""
    mod = isir.SpecModule(name="aliased")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.inputs.append(isir.Interface(name="b", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="acc", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="mix", condition="true",
        actions=["(write acc (| (& (read a) (read b)) (>> (read a) 4)))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="acc_bounded", kind="safety",
        expression={"kind": "always", "operand": "(le (read acc) 255)"}))
    res = run_smt_mc(mod, "acc_bounded")
    assert res is not None and res["status"] == "proved"


def test_run_smt_timeout_is_diagnosed(caplog):
    """A z3 timeout returns 'unknown' and logs explicitly (not silently)."""
    import logging
    from isir.verification.sat_gate.smt_encode import _run_smt
    with caplog.at_level(logging.WARNING, logger="isir.verification.sat_gate.smt_encode"):
        status = _run_smt(["(declare-const a (_ BitVec 8))", "(check-sat)"],
                          logic="QF_ABV", timeout=0)
    assert status == "unknown"
    assert any("timed out" in r.message for r in caplog.records)


def test_widened_next_state_coerces_to_register_width():
    """A UF returning 20 bits into a 16-bit register used to produce an
    ill-sorted equality (z3 'unknown'); the RHS now wraps to the register
    width (extract low 16 bits)."""
    mod = isir.SpecModule(name="wide_uf")
    mod.inputs.append(isir.Interface(name="m", direction="input", data_type="bits<16>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="y", kind="register",
                                          data_type="bits<16>", initial=0))
    mod.functions.append({"name": "exp", "params": [{"name": "x", "type": "bits<16>"}],
                          "return": "bits<20>", "body": None,
                          "recursive": False, "measure": None,
                          "effect": "pure", "contract": None})
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="apply", condition="true",
        actions=["(write y (exp (read m)))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="y_bounded", kind="safety",
        expression={"kind": "always", "operand": "(le (read y) 65535)"}))
    res = run_smt_mc(mod, "y_bounded")
    assert res is not None and res["status"] == "proved"


def test_compound_memory_index_coerces_to_addr_width():
    """A gather-style `(mem_read m (add (mul row 16) col))` into an 8-bit
    address domain used to produce a sort clash (z3 'unknown'); the index now
    zero-extends to the address width."""
    mod = isir.SpecModule(name="embed_like")
    mod.state_ops.append(isir.SpecStateOp(state_name="row", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="col", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="y", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="weight_mem", kind="memory", data_type="memory(bits<8>,256)"))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="gather", condition="true",
        actions=["(write y (mem_read weight_mem (add (mul (read row) 16) (read col))))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="i_bounds", kind="safety",
        expression={"kind": "always", "operand": "(le (read y) 255)"}))
    res = run_smt_mc(mod, "i_bounds")
    assert res is not None and res["status"] == "proved"


def test_flat_memory_form_supported():
    """A memory declared as `{"type": "bits<8>", "depth": 16}` (flat form)
    must be recognized and verify on the full design."""
    from isir.verification.sat_gate.isir_bridge import memories_of
    mod = isir.SpecModule(name="flatmem")
    mod.state_ops.append(isir.SpecStateOp(state_name="ptr", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="T", kind="memory",
        data_type={"type": "bits<8>", "depth": 16}))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="store", condition="true",
        actions=["(mem_write T (read ptr) 7)"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="ptr_bound", kind="safety",
        expression={"kind": "always", "operand": "(le (read ptr) 15)"}))
    assert memories_of(mod) == {"T": (8, 4)}
    res = run_smt_mc(mod, "ptr_bound")
    assert res is not None and res["status"] == "proved"


def test_flat_memory_depth_survives_ast_conversion():
    """The flat `{"type": "bits<8>", "depth": 16}` memory keeps its depth
    through the AST→Spec conversion (canonical memory(bits<8>,16) string)."""
    from isir.lowering.ast_to_isir import _serialize_type
    assert _serialize_type({"type": "bits<8>", "depth": 16}) == "memory(bits<8>, 16)"
    assert _serialize_type({"type": "bits<16>", "size": 256}) == "memory(bits<16>, 256)"
    assert _serialize_type({"type": "bits<8>"}) == "bits<8>"
    assert _serialize_type({"type": "memory", "elem": "bits<8>", "depth": 16}) == "memory(bits<8>, 16)"


def test_sibling_flat_memory_depth_end_to_end():
    """`type: "bits<8>"` with a sibling `depth: 16` (flat emitters) parses,
    converts, and verifies on the full design."""
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.isir_bridge import memories_of
    import tempfile, os
    src = '''
isir_version: "0.1"
module:
  name: sibmem
  resets:
    - name: rst
      polarity: active_high
      async: false
      affects: all
  state:
    - name: ptr
      kind: register
      type: "bits<4>"
      initial: 0
    - name: T
      kind: memory
      type: "bits<8>"
      depth: 16
  rules:
    - name: store
      condition: "true"
      action:
        - (mem_write T (read ptr) 7)
  properties:
    - name: ptr_bound
      kind: safety
      expression:
        kind: always
        operand: "(le (read ptr) 15)"
  proof_obligations:
    - property: ptr_bound
      status: unproved
      engine: model_checking
      backend: model_checking
'''
    with tempfile.NamedTemporaryFile("w", suffix=".isir", delete=False) as f:
        f.write(src)
        path = f.name
    try:
        sm = convert_ast_to_isir_module(parse_isir(path).module)
    finally:
        os.unlink(path)
    assert memories_of(sm) == {"T": (8, 4)}
    res = run_smt_mc(sm, "ptr_bound")
    assert res is not None and res["status"] == "proved"


def test_sibling_depth_on_handbuilt_specmodule():
    from isir.verification.sat_gate.isir_bridge import memories_of
    mod = isir.SpecModule(name="sibhand")
    mod.state_ops.append(isir.SpecStateOp(state_name="T", kind="memory",
                                          data_type="bits<8>", depth=16))
    assert memories_of(mod) == {"T": (8, 4)}


def test_uf_oversized_argument_truncates():
    """A 34-bit argument into a 32-bit UF used to be ill-sorted; the argument
    now extracts to the declared parameter width."""
    mod = isir.SpecModule(name="ufwide")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<16>"))
    mod.inputs.append(isir.Interface(name="b", direction="input", data_type="bits<18>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="y", kind="register",
                                          data_type="bits<16>", initial=0))
    mod.functions.append({"name": "rsqrt", "params": [{"name": "x", "type": "bits<32>"}],
                          "return": "bits<16>", "body": None,
                          "recursive": False, "measure": None,
                          "effect": "pure", "contract": None})
    # add of 16-bit and 18-bit operands renders at 18; concat grows further;
    # the 34-bit arg must truncate to rsqrt's 32-bit parameter.
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="norm", condition="true",
        actions=["(write y (rsqrt (add (read a) (read b))))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="y_bounded", kind="safety",
        expression={"kind": "always", "operand": "(le (read y) 65535)"}))
    res = run_smt_mc(mod, "y_bounded")
    assert res is not None and res["status"] == "proved"


def test_signed_blackbox_param_width_inferred():
    """`signed<bits<N>>` blackbox params parse to N bits and wider call
    arguments coerce down (no 34-vs-16 sort clash)."""
    from isir.verification.mc_smt import _blackbox_functions
    from isir.verification.sat_gate.isir_bridge import widths_of
    mod = isir.SpecModule(name="signed_uf")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<16>"))
    mod.inputs.append(isir.Interface(name="b", direction="input", data_type="bits<18>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="y", kind="register",
                                          data_type="signed<bits<16>>", initial=0))
    mod.functions.append({"name": "rsqrt", "params": [{"name": "x", "type": "signed<bits<16>>"}],
                          "return": "signed<bits<16>>", "body": None,
                          "recursive": False, "measure": None,
                          "effect": "pure", "contract": None})
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="norm", condition="true",
        actions=["(write y (rsqrt (add (read a) (read b))))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="y_bounded", kind="safety",
        expression={"kind": "always", "operand": "(le (read y) 65535)"}))
    assert _blackbox_functions(mod, widths_of(mod)) == {"rsqrt": ([16], 16)}
    res = run_smt_mc(mod, "y_bounded")
    assert res is not None and res["status"] == "proved"


def test_mem_store_value_coerces_to_element_width():
    """A 34-bit store value into a 16-bit-element memory used to be
    ill-sorted; the value now wraps (extract) to the element width."""
    mod = isir.SpecModule(name="layernorm_like")
    mod.inputs.append(isir.Interface(name="acc", direction="input", data_type="bits<34>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="tk", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="red", kind="memory", data_type="memory(bits<16>,16)"))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="redn", condition="true",
        actions=["(mem_write red (read tk) (div (read acc) 2))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="tk_bound", kind="safety",
        expression={"kind": "always", "operand": "(le (read tk) 15)"}))
    res = run_smt_mc(mod, "tk_bound")
    assert res is not None and res["status"] == "proved"


def test_assume_directives_exclude_spurious_ctis():
    """Without the assume directive a free input fabricates a spurious CTI;
    with it the environment is constrained and the property proves."""
    def build(with_assume):
        mod = isir.SpecModule(name="env_assume")
        mod.inputs.append(isir.Interface(name="en", direction="input", data_type="bool"))
        mod.state_ops.append(isir.SpecStateOp(state_name="fsm", kind="register",
                                              data_type="bits<1>", initial=0))
        mod.rule_ops.append(isir.SpecRuleOp(
            rule_name="tick", condition="(and (read en) (eq (read fsm) 0))",
            actions=["(write fsm 1)"]))
        if with_assume:
            mod.directive_ops.append(isir.SpecDirectiveOp(
                directive_name="env_assume", kind="assume",
                expression="(implies (read en) (eq (read fsm) 0))"))
        mod.property_ops.append(isir.SpecPropertyOp(
            prop_name="fsm_zero", kind="safety",
            expression={"kind": "always", "operand": "(eq (read fsm) 0)"}))
        return mod

    free = run_smt_mc(build(False), "fsm_zero")
    assert free is not None and free["status"] == "counterexample"
    constrained = run_smt_mc(build(True), "fsm_zero")
    assert constrained is not None and constrained["status"] == "proved"


def test_property_assumes_constrain_the_environment():
    mod = isir.SpecModule(name="prop_assume")
    mod.inputs.append(isir.Interface(name="en", direction="input", data_type="bool"))
    mod.state_ops.append(isir.SpecStateOp(state_name="fsm", kind="register",
                                          data_type="bits<1>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick", condition="(and (read en) (eq (read fsm) 0))",
        actions=["(write fsm 1)"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="fsm_zero", kind="safety",
        expression={"kind": "always", "operand": "(eq (read fsm) 0)"},
        assumes=["(implies (read en) (eq (read fsm) 0))"]))
    res = run_smt_mc(mod, "fsm_zero")
    assert res is not None and res["status"] == "proved"


def test_split_rules_merge_is_semantically_faithful():
    """The rule-splitting pass must not change the merged next-state
    semantics: `transitions_of` on the split module equals the original
    module's transitions for the fsm-ite + shared-write pattern."""
    from isir.lowering.split_rules import split_rules
    from isir.verification.sat_gate.isir_bridge import transitions_of
    from isir.utils.expr import eval_expr

    def build():
        mod = isir.SpecModule(name="fsm_split")
        mod.state_ops.append(isir.SpecStateOp(state_name="fsm", kind="register",
                                              data_type="bits<2>", initial=0))
        mod.state_ops.append(isir.SpecStateOp(state_name="k", kind="register",
                                              data_type="bits<4>", initial=0))
        mod.state_ops.append(isir.SpecStateOp(state_name="tk", kind="register",
                                              data_type="bits<4>", initial=0))
        mod.rule_ops.append(isir.SpecRuleOp(
            rule_name="step", condition="(lt (read k) 12)",
            rule_attributes=["split"],
            actions=["(write fsm (ite (eq (read k) 11) 3 (read fsm)))",
                     "(write tk (add (read k) 1))",
                     "(write k (add (read k) 1))"]))
        return mod

    orig = build()
    split = split_rules(orig)
    t_orig = transitions_of(orig)
    t_split = transitions_of(split)
    widths = {"fsm": 2, "k": 4, "tk": 4}
    for k in (0, 1, 10, 11, 15):
        for fsm in (0, 1, 2, 3):
            state = {"fsm": fsm, "k": k, "tk": 0}
            for reg in ("fsm", "k", "tk"):
                a = eval_expr(t_orig[reg], state, widths=widths)
                b = eval_expr(t_split[reg], state, widths=widths)
                assert a == b, f"split diverged at {reg} in {state}: {a} vs {b}"


def test_split_rules_sat_route_proves():
    from isir.lowering.split_rules import split_rules
    mod = isir.SpecModule(name="fsm_split2")
    mod.state_ops.append(isir.SpecStateOp(state_name="fsm", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="k", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="step", condition="(lt (read k) 11)",
        rule_attributes=["split"],
        actions=["(write fsm (ite (eq (read k) 11) 3 (read fsm)))",
                 "(write k (add (read k) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="k_bound", kind="safety",
        expression={"kind": "always", "operand": "(le (read k) 11)"}))
    res = run_smt_mc(split_rules(mod), "k_bound")
    assert res is not None and res["status"] == "proved"


def test_true_but_noninductive_invariant_strengthens():
    """An invariant that holds but is not inductive over unreachable states
    (fsm==3 with k!=0 never occurs from init) is proved via CTI strengthening."""
    mod = isir.SpecModule(name="nonind")
    mod.inputs.append(isir.Interface(name="start", direction="input", data_type="bool"))
    mod.state_ops.append(isir.SpecStateOp(state_name="fsm", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="k", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="enter", condition="(and (read start) (eq (read fsm) 0))",
        actions=["(write fsm 3)"]))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick", condition="(eq (read fsm) 3)",
        actions=["(write k (add (read k) 1))"]))
    # Holds: fsm==0 only at init where k==0.  Non-inductive: the SMT sees
    # states {fsm=0, k!=0} (unreachable — start would enter fsm=3 first... but
    # the transition allows fsm=0 with k!=0 as a *pre-state*).
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="enter_invariant", kind="safety",
        expression={"kind": "always",
                    "operand": "(implies (eq (read fsm) 0) (eq (read k) 0))"}))
    res = run_smt_mc(mod, "enter_invariant")
    # Either a plain proof or a strengthened proof — never a false CEX.
    assert res is not None
    assert res["status"] == "proved", res.get("error")


def test_strengthening_never_masks_genuine_cex():
    """A genuinely falsified property stays a counterexample."""
    mod = isir.SpecModule(name="genuine")
    mod.state_ops.append(isir.SpecStateOp(state_name="k", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="inc", condition="true",
        actions=["(write k (add (read k) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="k_lt2", kind="safety",
        expression={"kind": "always", "operand": "(lt (read k) 2)"}))
    res = run_smt_mc(mod, "k_lt2")
    assert res is not None and res["status"] == "counterexample"


def test_bare_mem_read_predicate_proves():
    """A property whose operand IS `(mem_read flag_mem idx)` (1-bit elements)
    compiles through the predicate path and proves on the full design."""
    mod = isir.SpecModule(name="flagmem")
    mod.state_ops.append(isir.SpecStateOp(state_name="idx", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="flag_mem", kind="memory", data_type="memory(bits<1>,4)"))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="set", condition="true",
        actions=["(mem_write flag_mem (read idx) 1)"]))
    # At init the flag memory is empty; the property holds via the idx==0
    # disjunct, and after the set via the mem_read predicate.
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="gather_ok", kind="safety",
        expression={"kind": "always",
                    "operand": "(or (mem_read flag_mem (read idx)) (eq (read idx) 0))"}))
    res = run_smt_mc(mod, "gather_ok")
    assert res is not None and res["status"] == "proved"


def test_sequential_schedule_chains_rules_in_smt():
    """The SMT transition for a sequential schedule chains the rules: a
    later rule sees the earlier rule's updates in the same step."""
    from isir.verification.sat_gate.isir_bridge import transitions_of
    mod = isir.SpecModule(name="seq_chain")
    mod.state_ops.append(isir.SpecStateOp(state_name="fsm", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="done", kind="register",
                                          data_type="bool", initial=False))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick1", condition="(eq (read fsm) 0)",
        actions=["(write fsm 1)"]))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick2", condition="(eq (read fsm) 1)",
        actions=["(write fsm 2)", "(write done true)"]))
    mod.schedule_op = isir.SpecScheduleOp(kind="sequential", rule_order=["tick1", "tick2"])
    t = transitions_of(mod)
    # The chained done transition fires when fsm==0 in the CURRENT state
    # (tick1 raises it to 1 in-stage, tick2 then sees 1).
    assert "done" in t and "(ite" in t["done"]
    from isir.utils.expr import eval_expr
    widths = {"fsm": 2, "done": 1}
    val = eval_expr(t["done"], {"fsm": 0, "done": 0}, widths=widths)
    assert val == 1, f"sequential chaining broken: done' = {val}"
    # And the parallel path (no schedule) does NOT set done from fsm==0.
    mod.schedule_op = None
    t2 = transitions_of(mod)
    val2 = eval_expr(t2["done"], {"fsm": 0, "done": 0}, widths=widths)
    assert val2 == 0, f"parallel semantics must not chain: done' = {val2}"


def _transition_spec(op, rule_cond="(eq (read fsm) 0)"):
    mod = isir.SpecModule(name="trans_t")
    mod.state_ops.append(isir.SpecStateOp(state_name="fsm", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="done", kind="register",
                                          data_type="bool", initial=False))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick", condition=rule_cond,
        actions=["(write fsm 1)", "(write done true)"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="t_prop", kind="transition",
        expression={"kind": "transition", "rule": "tick", "operand": op}))
    return mod


def test_transition_property_smt_proves():
    mod = _transition_spec("(eq (read fsm) 1)")
    res = run_smt_mc(mod, "t_prop")
    assert res is not None and res["status"] == "proved", res


def test_transition_property_smt_falsifies():
    mod = _transition_spec("(eq (read done) false)")
    res = run_smt_mc(mod, "t_prop")
    assert res is not None and res["status"] == "counterexample", res


def test_transition_memory_operand_encodes_without_keyerror():
    """A transition operand reading a memory reaches the two-state encoder:
    memories resolve through env/primed (no KeyError), yielding a verdict."""
    mod = isir.SpecModule(name="memtrans")
    mod.state_ops.append(isir.SpecStateOp(state_name="wptr", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="m", kind="memory",
        data_type={"type": "memory", "elem": "bits<8>", "depth": 16}))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="push", condition="(lt (read wptr) 15)",
        actions=["(write wptr (add (read wptr) 1))", "(mem_write m (read wptr) 255)"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="t", kind="transition",
        expression={"kind": "transition", "rule": "push",
                    "operand": "(eq (mem_read m (prev wptr)) 255)"}))
    res = run_smt_mc(mod, "t")
    assert res is not None and res["status"] in ("proved", "counterexample")


def test_widths_of_includes_outputs():
    from isir.verification.sat_gate.isir_bridge import widths_of
    mod = isir.SpecModule(name="outw")
    mod.outputs.append(isir.Interface(name="y", direction="output",
                                      data_type="bits<8>"))
    assert widths_of(mod).get("y") == 8


def test_always_base_memory_is_zero_initialized():
    """The incremental always-query BASE must constrain initial memories to the
    zero-filled array (matching _base_entail_memory); otherwise an invariant
    about untouched memory cells is falsely falsified at the initial state."""
    mod = isir.SpecModule(name="meminit")
    mod.state_ops.append(isir.SpecStateOp(state_name="w", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="m", kind="memory",
        data_type={"type": "memory", "elem": "bits<8>", "depth": 4}))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick", condition="(lt (read w) 3)",
        actions=["(write w (add (read w) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="p", kind="safety",
        expression={"kind": "always", "operand": "(eq (mem_read m 0) 0)"}))
    res = run_smt_mc(mod, "p")
    assert res is not None and res["status"] == "proved"


def test_transition_base_memory_is_zero_initialized():
    """The transition BASE query must constrain initial memories to the
    zero-filled array (before the fix it returned 'SAT at init')."""
    mod = isir.SpecModule(name="memtr")
    mod.state_ops.append(isir.SpecStateOp(state_name="idx", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="m", kind="memory",
                                          data_type="memory(bits<8>, 4)"))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick", condition="true",
        actions=["(write idx (add (read idx) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="t_prop", kind="transition",
        expression={"kind": "transition", "rule": "tick",
                    "operand": "(eq (mem_read m (prev idx)) 0)"}))
    res = run_smt_mc(mod, "t_prop")
    # Sound outcomes: either falls back (unresolved CTI) or, if it reports a
    # counterexample, it must not be the spurious "SAT at init".
    assert res is None or res["error"] != "Counterexample found (SAT at init)"


def test_transition_memory_property_proves():
    """fifo.read_returns_stored_data: a mem_read transition operand needs the
    memories kwarg in the transition terms and the memory-aware probe."""
    from pathlib import Path
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    spec = convert_ast_to_isir_module(
        parse_isir(Path("examples/fifo/fifo.isir")).module)
    res = run_smt_mc(spec, "read_returns_stored_data")
    assert res is not None and res["status"] == "proved", res


def test_transition_property_base_requires_rule_condition():
    import tempfile
    from pathlib import Path
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    txt = Path("examples/fifo/fifo.isir").read_text()
    old = "condition: (and read_en (gt (read count) 0))"
    assert old in txt
    txt = txt.replace(old, "condition: (and read_en (not write_en) (gt (read count) 0))", 1)
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "fifo_noconflict.isir"
        p.write_text(txt)
        spec = convert_ast_to_isir_module(parse_isir(p).module)
    res = run_smt_mc(spec, "write_increments")
    assert res is not None and res["status"] == "proved", res


def test_fifo_write_increments_falsified_by_later_rule_wins():
    from pathlib import Path
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    spec = convert_ast_to_isir_module(
        parse_isir(Path("examples/fifo/fifo.isir")).module)
    res = run_smt_mc(spec, "write_increments")
    # the transition CTI is not resolved to a full counterexample (the
    # reachability probe falls back), but it must no longer be proved.
    assert res is None or res["status"] != "proved", res


def test_pred_accepts_primed_bool_and_nary_and_or():
    """Two-state transition operands rewrite (read X) to __primed_X; a bare
    boolean primed state is a predicate, and and/or are n-ary in ISIR."""
    from isir.verification.sat_gate.smt_encode import _pred

    widths = {"a": 1, "b": 1, "c": 1}
    env = {"a": "a", "b": "b", "c": "c", "__primed_a": "an"}
    assert _pred("__primed_a", widths, env) == "(= an #b1)"
    assert _pred("(and a b c)", widths, env) == "(and (= a #b1) (= b #b1) (= c #b1))"
    assert _pred("(or a b c)", widths, env) == "(or (= a #b1) (= b #b1) (= c #b1))"


def test_boolean_transition_property_proves():
    """A transition property on a bool state (bare primed predicate) proves
    through the two-state SMT transition route."""
    from isir.verification.mc_smt import run_smt_mc

    mod = isir.SpecModule(name="btrans")
    mod.inputs.append(isir.Interface(name="go", direction="input", data_type="bool"))
    mod.state_ops.append(isir.SpecStateOp(state_name="busy", kind="register",
                                          data_type="bool", initial=False))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="r", condition="true",
                                        actions=["(write busy (read go))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="go_sets_busy", kind="transition",
        expression={"kind": "transition", "rule": "r",
                    "operand": "(implies go (read busy))"}))
    res = run_smt_mc(mod, "go_sets_busy")
    assert res is not None and res["status"] == "proved"
