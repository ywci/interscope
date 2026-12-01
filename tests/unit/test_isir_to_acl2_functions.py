# tests/unit/test_isir_to_acl2_functions.py
#
# Declared-function lowering (pure/stateful applications, fail-loud
# undeclared heads, encapsulate signatures).  Pure-Python checks — no
# ACL2 binary or community books required.

import unittest

class TestDeclaredFunctionLowering(unittest.TestCase):
    """Declared functions: pure/stateful rendering + fail-loud undeclared."""

    def _env(self, declared):
        state_indices = {"acc": 0}
        memory_names = []
        inputs = ["x"]
        return (state_indices, memory_names, inputs,
                {"acc": 8}, {"acc": "nat"}, {"x": "nat"},
                "st", declared, set(), None, None, "mem")

    def test_pure_declared_renders_application(self):
        from isir.lowering.isir_to_acl2 import _expr_to_acl2
        env = self._env({"recip": "pure"})
        out = _expr_to_acl2(["recip", "x"], *env)
        self.assertEqual(out, "(recip x)")

    def test_stateful_expression_positions_threads_state(self):
        from isir.lowering.isir_to_acl2 import _expr_to_acl2
        env = self._env({"OsMemAlloc": "stateful"})
        out = _expr_to_acl2(["OsMemAlloc", "x"], *env)
        self.assertEqual(out, "(mv-nth 1 (OsMemAlloc x st))")

    def test_stateful_action_position_threads_state(self):
        from isir.lowering.isir_to_acl2 import _action_to_acl2_update
        env = self._env({"LOS_SpinLockSave": "stateful"})
        out = _action_to_acl2_update("(LOS_SpinLockSave x)", *env)
        self.assertEqual(out, "(mv-nth 0 (LOS_SpinLockSave x st))")

    def test_undeclared_head_raises(self):
        from isir.lowering.isir_to_acl2 import _expr_to_acl2
        from isir.utils.expr import ExprError
        env = self._env({"recip": "pure"})
        with self.assertRaises(ExprError):
            _expr_to_acl2(["frobnicate", "x"], *env)

    def test_stateful_encapsulate_signature(self):
        """The generated encapsulate constrains (f args st) => (mv st val)."""
        from isir.lowering.isir_to_acl2 import convert
        from isir.dialects import isir
        mod = isir.SpecModule(name="stubmod")
        mod.functions.append({"name": "OsMemAlloc",
                              "params": [{"name": "size", "type": "bits<32>"}],
                              "return": "bits<64>", "body": None,
                              "recursive": False, "measure": None,
                              "effect": "stateful", "contract": None})
        mod.state_ops.append(isir.SpecStateOp(state_name="acc", kind="register",
                                              data_type="bits<64>", initial=0))
        out = convert(mod)
        raw = "\n".join(out.raw_forms)
        self.assertIn("(((OsMemAlloc * *) => (mv * *)", raw)
        self.assertIn(":formals (size st)", raw)


class TestActionBranchBugs(unittest.TestCase):
    """Bug 1 (write values must see the full declaration table) and Bug 2
    (computed lvalues must not crash the dispatch)."""

    def _spec(self, actions, effect="pure", mem=False):
        from isir.dialects import isir
        mod = isir.SpecModule(name="actmod")
        mod.inputs.append(isir.Interface(name="x", direction="input", data_type="bits<32>"))
        mod.state_ops.append(isir.SpecStateOp(state_name="acc", kind="register",
                                              data_type="bits<64>", initial=0))
        if mem:
            mod.state_ops.append(isir.SpecStateOp(
                state_name="m", kind="memory",
                data_type="memory(bits<8>,16)"))
        mod.functions.append({"name": "OsMemAlloc",
                              "params": [{"name": "size", "type": "bits<32>"}],
                              "return": "bits<64>", "body": None,
                              "recursive": False, "measure": None,
                              "effect": effect, "contract": None})
        mod.schedule_op = isir.SpecScheduleOp(kind="parallel")
        mod.rule_ops.append(isir.SpecRuleOp(rule_name="r", condition="true",
                                            actions=actions))
        return mod

    def test_declared_pure_function_in_write_value(self):
        """Bug 1: a non-recursive declared function in a write value renders."""
        from isir.lowering.isir_to_acl2 import convert
        mod = self._spec(["(write acc (OsMemAlloc (read x)))"], mem=True)
        out = convert(mod)
        step = [str(d) for d in out.defuns if d.func_name.endswith("step")][0]
        self.assertIn("(OsMemAlloc x)", step)

    def test_declared_stateful_function_in_write_value(self):
        from isir.lowering.isir_to_acl2 import convert
        mod = self._spec(["(write acc (OsMemAlloc (read x)))"], effect="stateful", mem=True)
        out = convert(mod)
        step = [str(d) for d in out.defuns if d.func_name.endswith("step")][0]
        self.assertIn("(mv-nth 1 (OsMemAlloc x (car acc0)))", step)

    def test_computed_lvalue_write_does_not_crash(self):
        """Bug 2: `(write (add (read i) 1) 7)` falls to the error path, no crash."""
        from isir.dialects import isir
        from isir.lowering.isir_to_acl2 import convert
        mod = self._spec(["(write (add (read x) 1) 7)"], mem=True)
        out = convert(mod)  # must not raise TypeError
        step = [str(d) for d in out.defuns if d.func_name.endswith("step")][0]
        self.assertIn("acc0", step)  # state pair bound; the action was skipped
