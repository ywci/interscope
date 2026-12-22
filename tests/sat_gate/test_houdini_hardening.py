# tests/sat_gate/test_houdini_hardening.py

import ast
from pathlib import Path
from isir.verification.sat_gate.houdini_assembler import run_houdini


_MODS = ["houdini_assembler.py", "relative_induction.py"]


def test_houdini_modules_never_use_evidence_action_or_disposition():
    """Soft-hint invariant: the Houdini modules may not import or call
    evidence_action/disposition (comments mentioning them are fine)."""
    root = Path(__file__).resolve().parents[2] / "src" / "isir" / "verification" / "sat_gate"
    for name in _MODS:
        tree = ast.parse((root / name).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id not in ("evidence_action", "disposition"), name
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("evidence_action", "disposition"), name
            if isinstance(node, ast.ImportFrom):
                for a in node.names:
                    assert a.name not in ("evidence_action", "disposition"), name
                assert node.module not in ("policy",), name


def test_houdini_result_is_deterministic():
    widths = {"x": 4}
    transitions = {"x": "(add (read x) 1)"}
    init = {"x": 0}
    cands = ["(le (read x) 15)", "(le (read x) 8)", "(eq (read x) 1)"]
    a = run_houdini(cands, transitions, widths, init)
    b = run_houdini(cands, transitions, widths, init)
    assert a.surviving == b.surviving
    assert [(r.candidate, r.reason, r.round) for r in a.removed] == \
           [(r.candidate, r.reason, r.round) for r in b.removed]
    assert a.rounds == b.rounds and a.solver_calls == b.solver_calls
