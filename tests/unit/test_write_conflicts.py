# tests/unit/test_write_conflicts.py
#
# Write-conflict candidate detection.

from isir.dialects import isir
from isir.lowering.write_conflicts import (
    write_conflicts, format_write_conflicts,
)


def _spec():
    mod = isir.SpecModule(name="wc")
    mod.state_ops = [
        isir.SpecStateOp(state_name="x", kind="register", data_type="bits<4>", initial=0),
        isir.SpecStateOp(state_name="m", kind="memory",
                         data_type="memory(bits<8>, 4)"),
    ]
    mod.rule_ops = [
        isir.SpecRuleOp(rule_name="r1", condition="true",
                        actions=["(write x 1)"]),
        isir.SpecRuleOp(rule_name="r2", condition="(read x)",
                        actions=["(write x 2)", "(mem_write m 0 1)"]),
        isir.SpecRuleOp(rule_name="r3", condition="true",
                        actions=["(mem_write m 0 2)"]),
    ]
    return mod


def test_detects_register_and_memory_conflicts():
    conflicts = {c.state: c for c in write_conflicts(_spec())}
    assert "x" in conflicts and "m" in conflicts
    assert {w.rule for w in conflicts["x"].writes} == {"r1", "r2"}
    assert {w.rule for w in conflicts["m"].writes} == {"r2", "r3"}
    lines = format_write_conflicts(list(conflicts.values()))
    assert any("state 'x'" in l for l in lines)


def test_no_conflict_for_single_writer():
    mod = _spec()
    mod.rule_ops = [mod.rule_ops[0]]
    assert write_conflicts(mod) == []


_WC_ISIR = """isir_version: "0.1"
module:
  name: wctest
  clocks:
    - name: clk
      edge: posedge
  resets:
    - name: rst
      polarity: active_high
      async: false
      affects: all
  state:
    - name: x
      kind: register
      type: "bits<4>"
      initial: 0
  rules:
    - name: r1
      condition: "true"
      action:
        - (write x 1)
    - name: r2
      condition: "true"
      action:
        - (write x 2)
  properties:
    - name: p
      kind: safety
      expression:
        kind: always
        operand: "(le (read x) 15)"
  proof_obligations:
    - property: p
      status: unproved
      engine: model_checking
      backend: model_checking
"""


def test_compile_strict_write_conflicts_flag(tmp_path):
    from isir.cli.compile import _setup_arg_parser, compile_spec

    p = tmp_path / "wctest.isir"
    p.write_text(_WC_ISIR)
    args = _setup_arg_parser().parse_args([str(p), "--strict-write-conflicts"])
    assert compile_spec(args) == 1
    args_ok = _setup_arg_parser().parse_args([str(p)])
    assert compile_spec(args_ok) == 0


def test_ordered_rules_is_priority_descending_stable():
    from isir.utils.rule_order import ordered_rules

    mod = isir.SpecModule(name="po")
    mod.rule_ops = [
        isir.SpecRuleOp(rule_name="low", condition="true", actions=[], priority=1),
        isir.SpecRuleOp(rule_name="mid_a", condition="true", actions=[], priority=5),
        isir.SpecRuleOp(rule_name="high", condition="true", actions=[], priority=9),
        isir.SpecRuleOp(rule_name="mid_b", condition="true", actions=[], priority=5),
    ]
    assert [r.rule_name for r in ordered_rules(mod)] == ["high", "mid_a", "mid_b", "low"]
