# src/isir/verification/refinement_contract.py
# 
# Optional refinement contract (state-map) validation.
# 
# A capability-level contract: it names the pieces used by a refinement proof
# (initial-state predicate, step relation, observation) and the ISIR states in
# scope, records a claim and the proof artifact backing it.  It carries no
# evidence-level labels; consumers map the capability result to their own
# levels.

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

_ALLOWED_STATUS = ("unproved", "assumed", "proved")
_REQUIRED_STATE_MAP_KEYS = ("initial", "step", "output")


@dataclass
class RefinementContract:
    state_map: Dict[str, Any] = field(default_factory=dict)
    scope: List[str] = field(default_factory=list)
    status: str = "unproved"
    proof_artifact: Optional[str] = None
    name: Optional[str] = None
    # optional: ISIR state -> candidate RTL signal name (for the refinement miter)
    signal_map: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "state_map": self.state_map,
            "scope": self.scope,
            "status": self.status,
            "proof_artifact": self.proof_artifact,
            "signal_map": self.signal_map,
        }


def load_refinement_contract(path: str) -> RefinementContract:
    """Load a JSON/YAML contract file into a RefinementContract."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except Exception:
        import yaml
        data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError("refinement contract must be a mapping")
    return RefinementContract(
        state_map=data.get("state_map") or {},
        scope=list(data.get("scope") or []),
        status=str(data.get("status", "unproved")),
        proof_artifact=data.get("proof_artifact"),
        name=data.get("name"),
        signal_map=dict(data.get("signal_map") or {}),
    )


def _spec_names(spec_module) -> set:
    names = set()
    for s in getattr(spec_module, "state_ops", []) or []:
        names.add(getattr(s, "state_name", ""))
    for o in getattr(spec_module, "outputs", []) or []:
        names.add(getattr(o, "name", ""))
    for i in getattr(spec_module, "inputs", []) or []:
        names.add(getattr(i, "name", ""))
    names.discard("")
    return names


def validate_refinement_contract(spec_module, contract: RefinementContract) -> List[str]:
    """Referential-consistency checks for a refinement contract.

    A `proved` claim is only accepted with an existing proof artifact; a
    bounded trace sample is not a proof of the state map.
    """
    errors: List[str] = []
    sm = contract.state_map or {}
    if not isinstance(sm, dict):
        return ["state_map must be a mapping"]
    for key in _REQUIRED_STATE_MAP_KEYS:
        if key not in sm:
            errors.append(f"state_map.{key} is required")

    names = _spec_names(spec_module)
    for item in contract.scope or []:
        if item not in names:
            errors.append(f"scope refers to unknown ISIR state/output '{item}'")

    if contract.status not in _ALLOWED_STATUS:
        errors.append(
            f"status '{contract.status}' is not one of {', '.join(_ALLOWED_STATUS)}")

    if contract.status == "proved":
        if not contract.proof_artifact:
            errors.append("status 'proved' requires a proof_artifact")
        else:
            art = str(contract.proof_artifact)
            if not Path(art).exists():
                errors.append(f"proof artifact not found: {art}")
    return errors
