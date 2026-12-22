#!/usr/bin/env python3
# scripts/houdini_baseline.py
#
# Checks whether a Houdini-assembled conjunction closes gate FORWARD rows.
#
# Candidate pool = the spec's own always-invariant operands.  For each design:
# baseline gate rows (same as the A0 baseline) -> run_houdini(candidates) ->
# require inductive + target-entailment + T3 certification -> count closings.
#
# Usage: PYTHONPATH=src .venv/bin/python scripts/houdini_experiment.py [--out FILE]

import argparse
import json
import time
from pathlib import Path

from isir.parser.parser import parse_isir
from isir.lowering.ast_to_isir import convert_ast_to_isir_module
from isir.verification.sat_gate.gate_runner import run_gate
from isir.verification.sat_gate.isir_bridge import (
    always_operand, initial_values, transitions_of, widths_of, memories_of,
)
from isir.verification.sat_gate.houdini_assembler import (
    run_houdini, entails, certify_conjunction,
)


def _load(path):
    return convert_ast_to_isir_module(parse_isir(Path(path)).module)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--glob", default="examples/*/*.isir")
    ap.add_argument("--out", default=None)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    files = sorted(Path(".").glob(args.glob))
    if args.limit:
        files = files[:args.limit]

    out = {"designs": 0, "baseline_forward": 0, "houdini_inductive": 0,
           "candidates_total": 0, "survivors_total": 0, "closed": 0,
           "closed_rows": [], "seconds": 0.0}
    t0 = time.time()
    for f in files:
        try:
            spec = _load(f)
        except Exception:
            continue
        rows, _ = run_gate(spec)
        cands = []
        for p in getattr(spec, "property_ops", []) or []:
            if getattr(p, "expression", None) and getattr(p.expression, "get", None):
                pass
            op = always_operand(spec, getattr(p, "prop_name", "?"))
            if op:
                cands.append(op)
        cands = list(dict.fromkeys(cands))
        fwd = [r for r in rows if getattr(r.evidence_action, "value", None) == "forward"]
        out["designs"] += 1
        out["baseline_forward"] += len(fwd)
        out["candidates_total"] += len(cands)
        if not fwd or not cands:
            continue
        w = widths_of(spec); t = transitions_of(spec); init = initial_values(spec)
        try:
            res = run_houdini(cands, t, w, init)
        except Exception:
            continue
        out["survivors_total"] += len(res.surviving)
        if not res.inductive:
            continue
        out["houdini_inductive"] += 1
        conj = res.survivors_conjunction()
        for r in fwd:
            tgt = always_operand(spec, r.property)
            if not tgt or not entails(conj, tgt, w):
                continue
            cert = certify_conjunction(conj, t, w, init)
            if cert.get("certified"):
                out["closed"] += 1
                out["closed_rows"].append({"file": str(f), "property": r.property})
    out["seconds"] = round(time.time() - t0, 2)
    print(json.dumps({k: v for k, v in out.items() if k != "closed_rows"}, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
