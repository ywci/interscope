# tests/unit/test_verify_direct_memory.py
#
# verify_direct: memory-state comparison (MEM| lines) and reference memory trace.

import shutil
import pytest
from isir.dialects import isir
from isir.lowering.verify_direct import _memory_depths, _tb, verify_direct
from isir.verification.reference_semantics import reference_trace


def _mem_spec():
    mod = isir.SpecModule(name="memvd")
    mod.clocks = [{"name": "clk", "edge": "posedge"}]
    mod.resets = [{"name": "rst", "polarity": "active_high", "async": False,
                   "affects": "all"}]
    mod.state_ops.append(isir.SpecStateOp(state_name="ptr", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="m", kind="memory",
                                          data_type="memory(bits<8>, 4)"))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="store255", condition="true",
        actions=["(mem_write m (read ptr) 255)"]))
    return mod


def test_memory_depths_parses_string_and_depth_attr():
    mod = _mem_spec()
    assert _memory_depths(mod) == {"m": 4}


def test_tb_emits_memory_dumps_only_when_requested():
    mod = _mem_spec()
    tb = _tb(mod, [], 1, include_memories=True)
    assert 'MEM|%0d|m|%0d|%0h' in tb and "dut.m[mi]" in tb
    assert "dut.m" not in _tb(mod, [], 1)


def test_reference_trace_collect_memories():
    mod = _mem_spec()
    trace, mtrace = reference_trace(mod, 2, inputs_seq=[{}, {}],
                                    collect_memories=True)
    assert len(trace) == 2 and len(mtrace) == 2
    assert mtrace[0] == {"m": {0: 255}} or mtrace[0].get("m", {}).get(0) == 255
    # default return shape is unchanged (plain list)
    assert isinstance(reference_trace(mod, 2, inputs_seq=[{}, {}]), list)


@pytest.mark.skipif(shutil.which("iverilog") is None or shutil.which("vvp") is None,
                    reason="iverilog/vvp not installed")
def test_verify_direct_agrees_with_memory(tmp_path):
    res = verify_direct(_mem_spec(), tmp_path, cycles=4, seed=0)
    assert res.status == "agreed", (res.status, res.message)


def test_memory_policy_reflects_reset_coverage():
    from isir.utils.memory import memory_policy
    mod = isir.SpecModule(name="mp")
    mod.state_ops = [isir.SpecStateOp(state_name="m", kind="memory",
                                      data_type="memory(bits<8>, 4)")]
    assert memory_policy(mod) == "assume_initialized"
    mod.resets = [{"name": "rst", "polarity": "active_high", "async": False,
                   "affects": "all"}]
    assert memory_policy(mod) == "reset_initialized"
    plain = isir.SpecModule(name="plain")
    assert memory_policy(plain) == "none"
