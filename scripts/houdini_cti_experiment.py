#!/usr/bin/env python3
# scripts/houdini_baseline.py
#
# CTI-derived Houdini candidates from harvest_s_prime_hint.
#
# For each baseline FORWARD obligation: harvest the s' cube hint (if the SMT
# model works), run Houdini over [hint] and over [target invariant, hint],
# then check inductance + target entailment + T3 certification.

import json
from pathlib import Path

from isir.parser.parser import parse_isir
from isir.lowering.ast_to_isir import convert_ast_to_isir_module
from isir.verification.sat_gate.isir_bridge import (
    always_operand, transitions_of, widths_of, initial_values,
)
from isir.verification.sat_gate.lemma_hint import harvest_s_prime_hint
from isir.verification.sat_gate.houdini_assembler import (
    run_houdini, entails, certify_conjunction,
)


def main():
    base = json.loads(Path("../interscope-docs/houdini-baseline.json").read_text())
    out = {"attempts": 0, "hints": 0, "errors": 0,
           "inductive_hint_only": 0, "certified_hint_only": 0,
           "inductive_with_inv": 0, "certified_with_inv": 0, "closed": 0}
    cache = {}
    for o in base["obligations"]:
        if o.get("evidence_action") != "forward" or o.get("has_memory"):
            continue
        design = o["design"]; prop = o["property"]
        path = f"examples/{design}/{design}.isir"
        try:
            if path not in cache:
                cache[path] = convert_ast_to_isir_module(parse_isir(path).module)
            spec = cache[path]
            w = widths_of(spec); t = transitions_of(spec); init = initial_values(spec)
            inv = always_operand(spec, prop)
            out["attempts"] += 1
            h = harvest_s_prime_hint(inv, t, w, prop, "h")
        except Exception:
            out["errors"] += 1
            continue
        if h is None:
            continue
        out["hints"] += 1
        pred = h.candidate_predicate
        try:
            r1 = run_houdini([pred], t, w, init)
            if r1.inductive and r1.survivors_conjunction():
                out["inductive_hint_only"] += 1
                c = certify_conjunction(r1.survivors_conjunction(), t, w, init)
                if c.get("certified"):
                    out["certified_hint_only"] += 1
                if c.get("certified") and entails(r1.survivors_conjunction(), inv, w):
                    out["closed"] += 1
            r2 = run_houdini([inv, pred], t, w, init)
            if r2.inductive and r2.survivors_conjunction():
                out["inductive_with_inv"] += 1
                c2 = certify_conjunction(r2.survivors_conjunction(), t, w, init)
                if c2.get("certified"):
                    out["certified_with_inv"] += 1
                if c2.get("certified") and entails(r2.survivors_conjunction(), inv, w):
                    out["closed"] += 1
        except Exception:
            out["errors"] += 1
    print(json.dumps(out, indent=2))
    Path("../interscope-docs/houdini-cti-experiment.json").write_text(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
