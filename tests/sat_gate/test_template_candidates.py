# tests/sat_gate/test_template_candidates.py
#
# Tests for the deterministic Houdini candidate templates.

from isir.verification.sat_gate.template_candidates import (
    template_atoms,
    propose_template_candidates,
)


def _design():
    tr = {"a": "(ite (lt (read a) 4) (add (read a) 1) 4)",
          "b": "(read a)", "c": "(eq (read b) 1)", "d": "(eq (read c) 0)"}
    w = {"a": 3, "b": 3, "c": 1, "d": 1}
    return tr, w


def test_template_atoms_implications_only_over_bool_signals():
    tr, w = _design()
    atoms = template_atoms(tr, w)
    assert "(implies (read c) (read d))" in atoms
    assert "(implies (read d) (read c))" in atoms
    assert not any("(implies (read a)" in x for x in atoms)  # a is 3-bit
    assert "(le (read a) 4)" in atoms


def test_propose_template_candidates_returns_verified_atom():
    tr, w = _design()
    want = "(le (read a) 4)"
    got = propose_template_candidates(want, tr, w,
                                      verifier=lambda c: c == want)
    assert got == [want]


def test_propose_template_candidates_pair_fallback():
    tr, w = _design()
    got = propose_template_candidates(
        "(le (read a) 4)", tr, w,
        verifier=lambda c: ("(implies (read c) (read d))" in c
                            and "(le (read a) 4)" in c))
    assert len(got) == 1 and got[0].startswith("(and ")


def test_propose_template_candidates_none_when_verifier_rejects():
    tr, w = _design()
    got = propose_template_candidates("(le (read a) 4)", tr, w,
                                      verifier=lambda c: False,
                                      try_pairs=False)
    assert got == []
