#!/usr/bin/env python3
# scripts/houdini_baseline.py
#
# SAT-gate metrics over a corpus.
#
# Runs the (unchanged) gate over a corpus and records the metric schema:
# obligation outcomes, evidence actions, timings, solver calls and a small
# IND_STEP profile (support size, memory presence).
#
# Usage:
#   PYTHONPATH=src .venv/bin/python scripts/houdini_baseline.py [glob] [--out FILE] [--limit N]

import argparse
import glob
import json
import time
from datetime import datetime
from pathlib import Path

SCHEMA = "houdini-baseline-1"


def _load(path):
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    return convert_ast_to_isir_module(parse_isir(Path(path)).module)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("pattern", nargs="?", default="examples/*/*.isir")
    ap.add_argument("--out", default=None)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    files = sorted(glob.glob(args.pattern))
    if args.limit:
        files = files[:args.limit]

    from isir.verification.sat_gate.gate_runner import run_gate
    from isir.verification.sat_gate.isir_bridge import (
        always_operand, transitions_of, memories_of,
    )
    from isir.verification.sat_gate.coi import compute_support
    from isir.utils.config_loader import load_config, houdini_config_hash

    designs = []
    obligations = []
    skipped = []
    actions = {}
    hist = {}
    t_start = time.time()
    for f in files:
        try:
            spec = _load(f)
        except Exception as e:  # noqa: BLE001
            skipped.append({"file": f, "reason": str(e)[:200]})
            continue
        td = time.time()
        try:
            rows, metrics = run_gate(spec)
        except Exception as e:  # noqa: BLE001
            skipped.append({"file": f, "reason": f"gate error: {str(e)[:200]}"})
            continue
        designs.append({
            "file": f, "design": getattr(spec, "name", Path(f).stem),
            "seconds": round(time.time() - td, 3),
            "eligible": metrics.eligible_pre, "gateable": metrics.gateable,
            "calls": metrics.calls,
            "coverage": round(metrics.coverage(), 4),
        })
        trans = transitions_of(spec)
        mems = memories_of(spec)
        for r in rows:
            act = r.evidence_action.value if r.evidence_action is not None else None
            actions[act] = actions.get(act, 0) + 1
            hist[r.step_status] = hist.get(r.step_status, 0) + 1
            support = None
            try:
                op = always_operand(spec, r.property)
                if op is not None:
                    support = len(compute_support(op, trans, mems))
            except Exception:  # noqa: BLE001
                pass
            obligations.append({
                "design": getattr(spec, "name", Path(f).stem),
                "property": r.property,
                "base_status": r.base_status, "step_status": r.step_status,
                "evidence_action": act,
                "certified": bool(getattr(r, "certified", False)),
                "support_size": support, "has_memory": bool(mems),
            })

    out = {
        "schema": SCHEMA,
        "generated_at": datetime.now().isoformat(),
        "glob": args.pattern,
        "designs": designs,
        "obligations": obligations,
        "summary": {
            "designs": len(designs), "obligations": len(obligations),
            "skipped": len(skipped),
            "evidence_actions": actions,
            "step_status_histogram": hist,
            "wall_seconds": round(time.time() - t_start, 2),
        },
        "skipped": skipped,
        "houdini_config_hash": houdini_config_hash(load_config()),
        "houdini_metrics": {
            "candidate_pool_size": 0, "houdini_rounds": 0,
            "solver_calls_per_round": [], "candidates_removed_per_round": [],
            "added_solver_time": 0.0, "recovered_timeouts": 0,
        },
    }
    text = json.dumps(out, indent=2)
    if args.out:
        Path(args.out).write_text(text)
        print(f"wrote {args.out}")
    print(json.dumps(out["summary"], indent=2))


if __name__ == "__main__":
    main()
