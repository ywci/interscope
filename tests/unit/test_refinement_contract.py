# tests/unit/test_refinement_contract.py
#
# Refinement-contract (state-map) validation.

import json
from isir.dialects import isir
from isir.verification.refinement_contract import (
    RefinementContract, load_refinement_contract, validate_refinement_contract,
)


def _spec():
    mod = isir.SpecModule(name="rc")
    mod.state_ops = [isir.SpecStateOp(state_name="x", kind="register",
                                      data_type="bits<4>", initial=0)]
    mod.outputs = []
    return mod


def _contract(**kw):
    base = dict(state_map={"initial": "init", "step": "step", "output": "obs"},
                scope=["x"], status="unproved", proof_artifact=None)
    base.update(kw)
    return RefinementContract(**base)


def test_validate_accepts_unproved_contract():
    assert validate_refinement_contract(_spec(), _contract()) == []


def test_validate_rejects_unknown_scope():
    errs = validate_refinement_contract(_spec(), _contract(scope=["nope"]))
    assert any("unknown ISIR state" in e for e in errs)


def test_validate_requires_state_map_keys():
    errs = validate_refinement_contract(_spec(), _contract(state_map={"initial": "i"}))
    assert any("state_map.step" in e for e in errs)
    assert any("state_map.output" in e for e in errs)


def test_proved_requires_proof_artifact(tmp_path):
    errs = validate_refinement_contract(_spec(), _contract(status="proved"))
    assert any("proof_artifact" in e for e in errs)
    art = tmp_path / "proof.json"
    art.write_text("{}")
    errs = validate_refinement_contract(
        _spec(), _contract(status="proved", proof_artifact=str(art)))
    assert errs == []
    errs = validate_refinement_contract(
        _spec(), _contract(status="proved", proof_artifact=str(tmp_path / "missing.json")))
    assert any("not found" in e for e in errs)


def test_load_contract_from_json(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"name": "n", "state_map": {"initial": "i", "step": "s",
                                                      "output": "o"},
                             "scope": ["x"], "status": "assumed"}))
    c = load_refinement_contract(str(p))
    assert c.name == "n" and c.status == "assumed" and c.scope == ["x"]
